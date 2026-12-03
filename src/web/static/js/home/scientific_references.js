(function (root) {
  "use strict";
  const key = "medchat-scientific-reference-v1";
  const unavailable = "当前展示的候选无法核验。";
  const clone = value => JSON.parse(JSON.stringify(value));
  const pointer = ref => ({trace_id: ref.trace_id, presentation_id: ref.presentation_id, revision: ref.revision});
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);

  function createController(options) {
    const {request, storage, onStatus = () => {}, onChange = () => {}} = options;
    let epoch = 0, selectionRevision = 0, collections = new Map(), active = null, selection = null, restoring = false;
    function save() {
      try {
        const views = [...collections.values()];
        if (!views.length || views.some(v => !v.confirmed)) {storage.removeItem(key); return;}
        const group = views.findIndex(v => v.reference.presentation_id === active);
        const index = selection && group >= 0 ? views[group].reference.ordered_keys.findIndex(k =>
          k[0] === selection.observation_id && k[1] === selection.candidate_id) : -1;
        const pointers = views.map(v => pointer(v.reference));
        const saved = pointers.length === 1 ? pointers[0] : {collections:pointers, group};
        storage.setItem(key, JSON.stringify({...saved, ...(index >= 0 ? {selected:index} : {})}));
      } catch (_) { onStatus("当前标签页存储不可用，刷新后无法自动恢复科研引用。"); }
    }
    function outgoing({includeUnselected = false} = {}) {
      const current = active && collections.get(active);
      if (includeUnselected && !current && Array.from(collections.values()).some(c => c.confirmed)) {
        return {unselected_candidate_collections: true};
      }
      return current?.confirmed ? {reference: pointer(current.reference), ...(selection ? {selection: clone(selection)} : {})} : {};
    }
    function changed() {onChange(outgoing());}
    function clear() {
      epoch++; restoring = false; collections.clear(); active = selection = null; save(); changed();
    }
    function startRequest() {
      epoch++; // keep confirmed context; invalidate pending ACKs/restores
      restoring = false;
      for (const collection of collections.values()) {
        if (!collection.confirmed) collection.pending = false;
      }
      changed();
    }
    function select(id, compoundKey) {
      const collection = collections.get(id);
      if (!collection?.confirmed || !collection.reference.ordered_keys.some(k => same(k, compoundKey))) {
        onStatus("请等待展示确认，或重新选择可用的候选。"); return false;
      }
      // Selection cancels stale restoration, not ACKs for other mounted views.
      selectionRevision++;
      active = id;
      selection = {observation_id: compoundKey[0], candidate_id: compoundKey[1]};
      save(); changed(); return true;
    }
    function didMount(result, payload) {
      return result?.mounted === true && same(result.ordered_keys, payload.reference.ordered_keys);
    }
    async function confirm(collection) {
      if (collection.pending || collection.confirmed) return;
      const ticket = epoch;
      collection.pending = true;
      collection.failed = false;
      changed();
      try {
        const result = await request("confirm", collection.reference);
        if (ticket !== epoch) return;
        if (result?.confirmed !== true) throw Error("unconfirmed");
        collection.confirmed = true;
        if (collection.only && !active) {
          active = collection.reference.presentation_id;
        }
        save();
      } catch (_) {
        if (ticket === epoch) {
          collection.failed = true;
          onStatus("候选已显示，确认失败。可在原卡片上重试确认。");
        }
      } finally {
        if (ticket === epoch) {collection.pending = false; changed();}
      }
    }
    async function present(payloads, render) {
      if (!payloads.length) return; // ordinary conversation retains the prior collection
      clear();
      const ticket = epoch;
      const pending = [];
      for (const payload of payloads) {
        try {
          const mounted = render(payload);
          if (!payload.reference || !didMount(mounted, payload)) {onStatus(unavailable); continue;}
          const ref = clone(payload.reference);
          const collection = {reference: ref, confirmed: false, pending: false, only: payloads.length === 1};
          collections.set(ref.presentation_id, collection);
          pending.push(confirm(collection));
        } catch (_) {onStatus(unavailable);}
      }
      await Promise.all(pending);
      if (ticket !== epoch) return;
      if (payloads.length > 1) onStatus("存在多个候选集合，请点击具体卡片选择要继续计算的分子。");
      changed();
    }
    async function loadCollection(p) {
      const restored = await request("restore", p);
      if (!restored || Object.keys(restored).sort().join() !== "events,expires_at,reference,source_status,warnings" ||
          !["succeeded", "partial"].includes(restored.source_status) || !Number.isFinite(restored.expires_at) ||
          restored.expires_at <= Date.now() / 1000 || !Array.isArray(restored.events) || restored.events.length !== 1 ||
          !Array.isArray(restored.warnings) || restored.warnings.some(w => typeof w !== "string" || w.length > 256)) throw Error("invalid restore");
      const normalized = root.HomeMoleculeCandidates.normalize(restored.events[0]);
      if (!normalized?.reference || !same(pointer(normalized.reference), p) || !same(normalized.reference, restored.reference)) throw Error("restore mismatch");
      const byId = new Map(normalized.candidates.map(c => [c.candidate_id, c]));
      const warnings = [...new Set([...normalized.warnings, ...restored.warnings])];
      if (restored.source_status === "partial") warnings.unshift("来源工作流仅部分完成；未完成分支的结果不可用。");
      return {...normalized, warnings, candidates: normalized.reference.ordered_keys.map(k => byId.get(k[1]))};
    }
    async function restore(render) {
      const ticket = ++epoch;
      const selectedAtStart = selectionRevision;
      try {
        const raw = storage.getItem(key);
        if (!raw) return;
        if (raw.length > 4096) throw Error("pointer too large");
        const {selected, ...saved} = JSON.parse(raw);
        const multi = Array.isArray(saved.collections);
        const group = multi ? saved.group : 0;
        const pointers = (multi ? saved.collections : [saved]).map(root.HomeMoleculeCandidates.normalizePointer);
        if (!pointers.length || pointers.length > 8 || pointers.some(p => !p || p.trace_id !== pointers[0].trace_id) ||
            new Set(pointers.map(p => p.presentation_id)).size !== pointers.length) throw Error("invalid pointers");
        restoring = true;
        collections.clear(); active = selection = null; changed();
        const payloads = await Promise.all(pointers.map(loadCollection));
        if (ticket !== epoch || selectedAtStart !== selectionRevision) return;
        const ref = Number.isInteger(group) ? payloads[group]?.reference : null;
        const choice = ref && Number.isInteger(selected) && selected >= 0 ? ref.ordered_keys[selected] : null;
        const ordinal = choice ? payloads.slice(0, group).reduce((n,p) => n + p.candidates.length, selected + 1) : null;
        for (const payload of payloads) {
          if (!didMount(render(payload, ordinal), payload)) throw Error("restore not mounted");
        }
        collections = new Map(payloads.map(({reference}) => [reference.presentation_id, {reference, confirmed:true}]));
        active = ref?.presentation_id || null;
        selection = choice ? {observation_id: choice[0], candidate_id: choice[1]} : null;
        save();
      } catch (err) {
        if (ticket !== epoch || selectedAtStart !== selectionRevision) return;
        if (err?.retryable || err?.name === "AbortError" || err instanceof TypeError && restoring) {
          onStatus("候选核验暂时失败，网络恢复后可刷新重试。");
        } else {
          clear(); onStatus("科研引用无法恢复，请重新选择候选。");
        }
      } finally {
        if (ticket === epoch) {restoring = false; changed();}
      }
    }
    return {clear, startRequest, select, present, restore, outgoing,
      isRestoring: () => restoring,
      canRetry: id => collections.get(id)?.failed === true,
      retry: id => collections.get(id)?.failed === true && confirm(collections.get(id)),
      isConfirmed: id => collections.get(id)?.confirmed === true};
  }
  root.HomeScientificReferences = {createController};
})(window);
