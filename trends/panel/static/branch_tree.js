"use strict";

(() => {
  const host = document.getElementById("branch-tree");
  const status = document.getElementById("tree-status");
  let generation = 0;
  let cache = new Map();
  let instances = new Map();
  let rootList;
  let deletePlan = null;
  let deleteRequestId = null;
  let deleteTimer = null;
  let deleteTerm = null;
  let finishedDeleteId = null;

  function stopWatching() {
    clearTimeout(deleteTimer);
    deleteRequestId = null;
  }

  async function finishDelete(result, id, term) {
    if (deleteRequestId !== id) return;
    finishedDeleteId = id;
    stopWatching();
    document.getElementById('delete-dialog').close();
    const removed = result.removed?.length ?? result.removed_count;
    const kept = result.preserved?.length ?? result.preserved_count;
    document.getElementById('notice').textContent = `Безвозвратно удалено узлов: ${removed}. Общих потомков сохранено: ${kept}.`;
    clearMissingSelection(term);
    await refresh();
  }

  function watchDelete(id, term) {
    deleteTerm = term;
    const poll = async () => {
      if (deleteRequestId !== id) return;
      try {
        const response = await fetch('/api/delete-status?'+new URLSearchParams({request_id:id}));
        if (deleteRequestId !== id) return;
        if (response.status !== 404) {
          const value = await response.json();
          if (!response.ok) throw Error(value.error);
          if (value.state === 'completed') {await finishDelete(value,id,term); return;}
          if (value.state === 'failed' || value.state === 'cancelled') {
            stopWatching();
            document.getElementById('delete-message').textContent = value.error || 'Удаление отменено. Данные сохранены.';
            await refresh();
            return;
          }
          renderOperation(value);
          document.getElementById('delete-message').textContent =
            `Удаление «${term}» принято. Ждём завершения текущей проверки: ${value.elapsed || 0} с. Затем узлы удалятся, и дерево обновится автоматически. Можно оставить страницу открытой или вернуться позже.`;
        }
      } catch (error) {
        if (deleteRequestId === id) document.getElementById('delete-message').textContent =
          'Связь временно недоступна. Автоматически проверяем результат; повторно нажимать удаление не нужно.';
      } finally {
        if (deleteRequestId === id) deleteTimer = setTimeout(poll,1000);
      }
    };
    deleteTimer = setTimeout(poll,250);
  }

  function clearMissingSelection(term) {
    if (currentTerm() !== term) return;
    history.replaceState(history.state, '', location.pathname + location.search);
    document.getElementById('detail').replaceChildren(
      element('h2', 'Запрос удалён'),
      element('p', `«${term}» больше нет в рабочей базе. Выберите другой запрос в обновлённом дереве.`));
    document.getElementById('crumbs').replaceChildren();
    document.getElementById('error').textContent = '';
    if (!deleteRequestId) {
      deletePlan = null;
      document.getElementById('delete-confirm').disabled = true;
      document.getElementById('delete-dialog').close();
    }
    window.dispatchEvent(new Event('hashchange'));
  }

  async function loadDeletePlan(term) {
    const response = await fetch('/api/delete-plan?'+new URLSearchParams({term}));
    const plan = await response.json();
    if (response.status === 404) {
      clearMissingSelection(term);
      await refresh();
      return;
    }
    if (!response.ok) throw Error(plan.error || 'Не удалось проверить ветку');
    deletePlan = plan;
    document.getElementById('delete-summary').textContent =
      `«${term}»: ${plan.remove.length} узлов, ${plan.counts.batch || 0} рядов, ${plan.counts.series || 0} точек. Общих потомков сохраняется: ${plan.preserved.length}.`;
    for (const [id,values] of [['delete-nodes',plan.remove],['keep-nodes',plan.preserved],['keep-ancestors',plan.ancestors]]) {
      document.getElementById(id).replaceChildren(...values.map(value => element('li',value)));
    }
    document.getElementById('delete-message').textContent = '';
    document.getElementById('delete-confirm').disabled = false;
    document.getElementById('delete-dialog').showModal();
  }

  function deleteControls() {
    const heading = document.querySelector('#detail h2');
    const actions = document.querySelector('#detail .actions');
    if (!heading || !actions || document.getElementById('delete-open')) return;
    const button = element('button','Удалить ветку');
    button.id = 'delete-open';
    button.onclick = () => loadDeletePlan(heading.textContent).catch(error => { status.textContent = error.message; });
    actions.append(button);
  }

  function renderOperation(value) {
    const box = document.getElementById('tree-operation');
    if (value?.request_id === finishedDeleteId) value = null;
    box.hidden = !value;
    box.replaceChildren();
    if (!value) return;
    box.append(element('span',`Удаление «${value.term}»: ждём безопасного завершения текущей проверки${value.elapsed === undefined ? '' : ' · '+value.elapsed+' с'}. Продолжится автоматически. `));
    if (!deleteRequestId) {
      deleteRequestId = value.request_id;
      watchDelete(value.request_id,value.term);
    }
    const cancel = element('button',value.state==='committed'?'Завершить операцию':'Отменить ожидание удаления');
    cancel.onclick = async () => {
      try {
        await cancelDelete();
      } catch(error) { status.textContent = error.message; }
    };
    box.append(cancel);
  }

  document.getElementById('delete-confirm').onclick = async () => {
    if (!deletePlan || deleteRequestId) return;
    const id = crypto.randomUUID();
    const term = deletePlan.term;
    deleteRequestId = id;
    watchDelete(id,term);
    document.getElementById('delete-confirm').disabled = true;
    document.getElementById('delete-message').textContent = 'Отправляем команду. Завершение текущей проверки, удаление и обновление дерева выполнятся автоматически.';
    try {
      const response = await fetch('/api/delete',{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({term:deletePlan.term,fingerprint:deletePlan.fingerprint,request_id:id})});
      const result = await response.json();
      if (deleteRequestId !== id) return;
      if (!response.ok) {
        stopWatching();
        document.getElementById('delete-message').textContent = (result.error || 'Удаление не выполнено')+' Обновите предварительный просмотр перед повтором.';
        await refresh();
        return;
      }
      await finishDelete(result,id,term);
    } catch(error) {
      if (deleteRequestId === id) document.getElementById('delete-message').textContent =
        'Ответ задержался или связь прервалась. Проверяем результат автоматически; повторно нажимать удаление не нужно.';
    }
  };
  document.getElementById('delete-reload').onclick = () => {
    if (!deleteRequestId && deletePlan) loadDeletePlan(deletePlan.term).catch(error => {
      document.getElementById('delete-message').textContent = error.message;
    });
  };
  async function cancelDelete() {
    if (deleteRequestId) {
      const response = await fetch('/api/delete-cancel',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({request_id:deleteRequestId})});
      const result = await response.json();
      if (!response.ok) throw Error(result.error);
      if (result.committed) {
        const receipt = await fetch('/api/delete-status?'+new URLSearchParams({request_id:deleteRequestId}));
        if (!receipt.ok) throw Error('Не удалось получить итог удаления. Проверка продолжится автоматически.');
        await finishDelete(await receipt.json(),deleteRequestId,deleteTerm);
        return;
      }
      stopWatching();
      document.getElementById('notice').textContent = 'Ожидание удаления отменено. Данные сохранены.';
      await refresh();
    }
    document.getElementById('delete-dialog').close();
  }
  document.getElementById('delete-cancel').onclick = () => cancelDelete().catch(error => {
    document.getElementById('delete-message').textContent = error.message;
  });
  document.getElementById('delete-dialog').addEventListener('cancel',event => {
    event.preventDefault();
    cancelDelete().catch(error => { document.getElementById('delete-message').textContent = error.message; });
  });

  function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  }

  function currentTerm() {
    try { return decodeURIComponent(location.hash.slice(1)); }
    catch { return ""; }
  }

  async function request(parameters = {}) {
    const response = await fetch("/api/tree?" + new URLSearchParams(parameters));
    const value = await response.json();
    if (!response.ok) throw Object.assign(Error(value.error || "Не удалось загрузить дерево"), {status: response.status});
    return value;
  }

  function childrenOf(term) {
    const currentCache = cache;
    if (!currentCache.has(term)) {
      const promise = request({ parent: term }).catch(error => {
        currentCache.delete(term);
        throw error;
      });
      currentCache.set(term, promise);
    }
    return currentCache.get(term);
  }

  function markSelection() {
    const term = currentTerm();
    for (const instance of instances.values()) {
      const selected = instance.term === term;
      instance.row.classList.toggle("selected", selected);
      if (selected) instance.link.setAttribute("aria-current", "true");
      else instance.link.removeAttribute("aria-current");
    }
  }

  const kindNames = { weight: "сравнение", related: "связанные", discovery: "подсказки" };

  function workingBadge(items) {
    const badge = element("span", "в работе", "tree-badge working");
    badge.title = items.map(w => (kindNames[w.kind] || w.kind) + " · " + w.owner).join(", ");
    return badge;
  }

  // Tasks last seconds: refresh only the «в работе» marks of the drawn nodes (#34).
  async function refreshWorking() {
    try {
      const response = await fetch("/api/nodes?" + new URLSearchParams({ mode: "working" }));
      if (!response.ok) return;
      const busy = new Map((await response.json()).items.map(item => [item.term, item.working]));
      for (const instance of instances.values()) {
        instance.row.querySelector(".tree-badge.working")?.remove();
        const items = busy.get(instance.term);
        if (items && items.length) instance.row.querySelector(".tree-weight").after(workingBadge(items));
      }
    } catch (error) {
      // the next tick tries again; the tree itself stays as it is
    }
  }
  setInterval(refreshWorking, 15000);

  function makeNode(node, ancestors = []) {
    const version = generation;
    const path = [...ancestors, node.term];
    const cycle = ancestors.includes(node.term);
    const item = element("li");
    const row = element("div", undefined, "tree-row");
    const link = element("a", node.term, "tree-term");
    link.href = "#" + encodeURIComponent(node.term);
    link.title = node.term;
    link.addEventListener("click", event => event.stopPropagation());
    const score = element("span", node.weight
      ? node.weight.score.toFixed(4) + " / 100" : "не измерен", "tree-weight");
    score.title = "Общий вес запроса; соседние ветки отсортированы по убыванию веса";
    row.append(link, score);
    if (node.working && node.working.length) row.append(workingBadge(node.working));
    if (node.blocked) row.append(element("span", "не расширять", "tree-badge cut"));
    if (!node.reachable) row.append(element("span", "без пути", "tree-badge"));
    if (node.parents > 1) {
      const shared = element("span", "общий · " + node.parents + " родителей", "tree-badge");
      shared.title = "Один запрос имеет несколько родителей; результаты и задания общие";
      row.append(shared);
    }
    if (cycle) row.append(element("span", "цикл", "tree-badge cycle"));
    const instance = { term: node.term, path, row, link, details: null, load: null };
    instances.set(JSON.stringify(path), instance);

    if (node.children && !cycle) {
      const details = element("details");
      const summary = element("summary");
      summary.append(row, element("span", " · " + node.children + " веток", "tree-count"));
      const list = element("ul");
      details.append(summary, list);
      item.append(details);
      instance.details = details;
      let loaded = false;
      let loading;
      instance.load = () => {
        if (loaded) return Promise.resolve();
        if (loading) return loading;
        list.replaceChildren(element("li", "Загрузка веток…", "muted"));
        loading = childrenOf(node.term).then(data => {
          if (version !== generation) return;
          list.replaceChildren(...data.nodes.map(child => makeNode(child, path)));
          loaded = true;
          markSelection();
        }).catch(error => {
          if (version !== generation) return;
          const message = element("li", error.message + " ", "tree-error");
          const retry = element("button", "Повторить");
          retry.onclick = () => instance.load();
          message.append(retry);
          list.replaceChildren(message);
        }).finally(() => { loading = null; });
        return loading;
      };
      details.addEventListener("toggle", () => {
        if (details.open) instance.load();
      });
    } else {
      item.classList.add("tree-leaf");
      item.append(row);
    }
    return item;
  }

  async function reveal(term, data, scroll = true) {
    if (!term) return;
    const version = generation;
    const roots = data || await request({ focus: term });
    if (version !== generation || currentTerm() !== term) return;
    let prefix = [];
    for (const step of roots.path || []) {
      prefix.push(step);
      let instance = instances.get(JSON.stringify(prefix));
      if (!instance && prefix.length === 1) {
        // A disconnected component still has a visible, inspectable local root.
        const root = roots.nodes.find(node => node.term === step);
        if (!root) return;
        rootList.append(makeNode(root));
        instance = instances.get(JSON.stringify(prefix));
      }
      if (version !== generation || !instance) return;
      if (instance.details) {
        instance.details.open = true;
        await instance.load();
      }
    }
    markSelection();
    const selected = instances.get(JSON.stringify(prefix));
    if (scroll && selected) selected.row.scrollIntoView({ block: "nearest" });
  }

  async function refresh() {
    const openPaths = [...instances.values()]
      .filter(instance => instance.details?.open).map(instance => instance.path);
    const version = ++generation;
    status.textContent = "Загрузка дерева…";
    try {
      let term = currentTerm();
      let data;
      try {
        data = await request(term ? { focus: term } : {});
      } catch (error) {
        if (error.status !== 404 || !term) throw error;
        if (version !== generation || currentTerm() !== term) return;
        clearMissingSelection(term);
        term = '';
        data = await request();
      }
      if (version !== generation) return;
      renderOperation(data.operation);
      cache = new Map();
      instances = new Map();
      rootList = element("ul", undefined, "query-tree");
      rootList.append(...data.nodes.map(node => makeNode(node)));
      host.replaceChildren(rootList);
      if (!data.nodes.length) host.append(element("p", "Начальные темы пока отсутствуют."));
      // Restore only previously opened paths; never unfold the whole cyclic graph.
      for (const path of openPaths.sort((a, b) => a.length - b.length)) {
        if (version !== generation) return;
        const instance = instances.get(JSON.stringify(path));
        if (instance?.details) {
          instance.details.open = true;
          await instance.load();
        }
      }
      if (term) await reveal(term, data, false);
      else if (!openPaths.length && data.nodes.length) {
        const first = instances.get(JSON.stringify([data.nodes[0].term]));
        if (first.details) { first.details.open = true; await first.load(); }
      }
      if (version !== generation) return;
      markSelection();
      deleteControls();
      status.textContent = "Дерево обновлено: " + new Date(data.updated * 1000).toLocaleTimeString("ru-RU");
    } catch (error) {
      if (version === generation) status.textContent = error.message;
    }
  }

  document.getElementById("tree-refresh").onclick = refresh;
  document.getElementById("query-add").onsubmit = async event => {
    event.preventDefault();
    const input = document.getElementById("new-queries");
    const message = document.getElementById("query-message");
    const button = document.getElementById("query-submit");
    const terms = input.value.split(/\r?\n/).map(term => term.trim()).filter(Boolean);
    button.disabled = true;
    message.textContent = "Добавляю запросы в очередь…";
    try {
      const response = await fetch("/api/queries", {method: "POST",
        headers: {"Content-Type": "application/json"}, body: JSON.stringify({terms})});
      const result = await response.json();
      if (!response.ok) throw Error(result.error || "Не удалось добавить запросы");
      message.textContent = `Добавлено: ${result.added.length}. Уже известны: ${result.existing}. Запросы доступны как начальные темы.`;
      input.value = "";
      await refresh();
    } catch (error) {
      message.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  };
  document.getElementById("tree-collapse").onclick = () => {
    for (const instance of instances.values()) {
      if (instance.details) instance.details.open = false;
    }
  };
  window.addEventListener("hashchange", () => {
    markSelection();
    reveal(currentTerm()).catch(error => { status.textContent = error.message; });
  });
  new MutationObserver(() => {
    if (document.getElementById("notice").textContent) refresh();
  }).observe(document.getElementById("notice"), { childList: true, subtree: true });
  // The existing detail poll detects deletion in another tab or browser.
  const errorBox = document.getElementById('error');
  new MutationObserver(() => {
    if (currentTerm() && errorBox.textContent === 'Узел не найден') refresh();
  }).observe(errorBox, {childList: true, subtree: true});
  new MutationObserver(deleteControls).observe(document.getElementById('detail'),
    {childList:true,subtree:true,attributes:true,attributeFilter:['disabled']});
  refresh();
})();
