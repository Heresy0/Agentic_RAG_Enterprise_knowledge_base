const editableRoles = new Set(["reference", "instruction"]);
const roleLabels = {
  reference: "参考资料", instruction: "指导书", inspection: "检验规范", change_notice: "变更通知",
  event_record: "工单事件记录", inspection_record: "工单检验记录", route: "工艺路线",
};
const listFields = ["product_models", "operation_codes", "plant_codes", "route_revisions", "work_order_ids"];
const dateFields = ["effective_from", "effective_to"];
const identityFields = ["document_family_id", "document_code", "business_revision"];

export function createManufacturingDocumentReview({
  createElement, api, basePath, doc, valid, onDocumentChanged, setBusy, notify,
  onDirtyChange = () => {}, onStale = () => {}, allowMutation = () => true,
}) {
  const root = createElement("details", undefined, "manufacturing-review-panel");
  const message = createElement("p", "打开后加载当前文档的制造标注。", "answer-meta");
  message.setAttribute("role", "status");
  const retry = createElement("button", "重新加载制造标注", "secondary");
  retry.type = "button";
  retry.hidden = true;
  root.append(createElement("summary", "制造适用性标注"), message, retry);

  const endpoint = basePath + "/manufacturing-metadata";
  let current = doc, annotation = null, revision = 0, loaded = false, pending, busy = false, stale = false;
  let fieldset, save, review, anchorList, note, publicationWarning, savedForm;
  const fields = {}, labels = {};
  let anchors = [];

  function metadata() {
    const data = { ...annotation?.data };
    for (const [key, control] of Object.entries(fields)) {
      const value = control.value.trim();
      data[key] = listFields.includes(key) ? value.split(/\r?\n/).map(item => item.trim()).filter(Boolean)
        : dateFields.includes(key) ? value || null : value;
    }
    data.source_anchors = anchors.slice();
    return data;
  }

  function updateControls() {
    if (!fieldset) return;
    if (fields.document_role.value === "instruction" && fields.scope_kind.value === "company") {
      fields.scope_kind.value = "product_operation";
    }
    const workOrderScope = fields.scope_kind.value === "work_order";
    labels.work_order_ids.hidden = !workOrderScope && !fields.work_order_ids.value.trim();
    const dirty = JSON.stringify(metadata()) !== savedForm;
    onDirtyChange(dirty);
    fieldset.disabled = busy;
    publicationWarning.hidden = !["published", "legacy_published"].includes(current.publication?.state);
    const unavailable = busy || stale || current.status !== "ready";
    save.disabled = unavailable;
    review.disabled = unavailable || dirty || annotation?.state !== "draft"
      || annotation.document_version !== current.version || annotation.document_content_hash !== current.content_hash;
  }

  function mutationAllowed() {
    return valid() && !stale && !busy && allowMutation();
  }

  function renderAnchors() {
    anchorList.replaceChildren();
    if (!anchors.length) anchorList.append(createElement("p", "尚未选择摘录。", "answer-meta"));
    anchors.forEach((anchor, index) => {
      const item = createElement("div");
      item.append(createElement("pre", anchor.quote));
      const remove = createElement("button", "移除摘录", "secondary");
      remove.type = "button";
      remove.addEventListener("click", () => {
        if (!mutationAllowed()) return;
        anchors.splice(index, 1);
        renderAnchors();
        updateControls();
      });
      item.append(remove);
      anchorList.append(item);
    });
  }

  function setMessage(text, error = false) {
    message.textContent = text;
    if (error) notify(text, true);
  }

  function updateFromServer(data) {
    if (data.document.version !== doc.version
        || (doc.content_hash && data.document.content_hash !== doc.content_hash)) {
      stale = true;
      onDocumentChanged(data.document, data.manufacturing);
      setMessage("文档版本已变化，请关闭并重新打开复核窗口。", true);
      return false;
    }
    current = data.document;
    annotation = data.manufacturing;
    revision = data.revision;
    onDocumentChanged(current, annotation);
    return true;
  }

  function renderForm() {
    const prior = annotation?.data;
    if (prior && !editableRoles.has(prior.document_role)) {
      setMessage(`当前为${roleLabels[prior.document_role] || prior.document_role}，本表单支持参考资料和指导书。`);
      return;
    }
    const values = { document_role: "reference", source_kind: "formal_document",
      scope_kind: "company", business_timezone: "Asia/Shanghai", ...prior };
    fieldset = createElement("fieldset", undefined, "manufacturing-review-fields");
    fieldset.append(createElement("legend", "标注内容"));
    const addField = (key, title, options, type = "text", container = fieldset) => {
      const control = createElement(options ? "select" : listFields.includes(key) ? "textarea" : "input");
      control.name = key;
      if (options) {
        for (const [value, label] of options) {
          const option = createElement("option", label); option.value = value; control.append(option);
        }
      } else if (listFields.includes(key)) {
        control.rows = 2; control.placeholder = "每行一项";
      } else {
        control.type = type; if (type === "text") control.maxLength = 64;
      }
      control.value = Array.isArray(values[key]) ? values[key].join("\n") : values[key] || "";
      control.addEventListener("input", updateControls);
      control.addEventListener("change", updateControls);
      const label = createElement("label", title); label.append(control);
      container.append(label); fields[key] = control; labels[key] = label;
    };

    addField("document_role", "资料角色", [...editableRoles].map(role => [role, roleLabels[role]]));
    addField("document_family_id", "文件系列编号");
    addField("document_code", "文件编号");
    addField("business_revision", "业务版次");
    addField("scope_kind", "适用范围", [["company", "公司范围"], ["product_operation", "产品与工序"],
      ["work_order", "指定工单"]]);
    addField("product_models", "产品型号");
    addField("operation_codes", "工序代码");
    addField("work_order_ids", "工单号");

    const more = createElement("details");
    more.append(createElement("summary", "更多适用条件"));
    const additional = createElement("div", undefined, "manufacturing-review-fields");
    addField("source_kind", "来源类型", [["formal_document", "正式文件"], ["written_notice", "书面通知"],
      ["historical_record", "历史记录"]], "text", additional);
    addField("plant_codes", "工厂代码", null, "text", additional);
    addField("route_revisions", "工艺路线版本", null, "text", additional);
    addField("effective_from", "生效日期", null, "date", additional);
    addField("effective_to", "失效日期", null, "date", additional);
    addField("business_timezone", "业务时区", null, "text", additional);
    more.append(additional); fieldset.append(more);

    const evidence = createElement("div", undefined, "manufacturing-review-anchors");
    evidence.append(createElement("h3", "原文摘录"),
      createElement("p", "在下方预览中选中文字，再点「引用原文」。没有选中文字时，可引用该分块的全部正文，最多 4,000 字。", "answer-meta"));
    anchorList = createElement("div"); evidence.append(anchorList); fieldset.append(evidence);
    anchors = [...(prior?.source_anchors || [])];
    renderAnchors();

    note = createElement("textarea");
    note.name = "review_note";
    note.maxLength = 2000;
    note.value = annotation?.review_note || "";
    const noteLabel = createElement("label", "制造标注说明（必填）");
    noteLabel.append(note); fieldset.append(noteLabel);
    const actions = createElement("div", undefined, "manufacturing-review-actions");
    save = createElement("button", "保存标注草稿", "secondary");
    review = createElement("button", "复核标注", "secondary");
    save.type = review.type = "button";
    save.addEventListener("click", () => submit("draft"));
    review.addEventListener("click", () => submit("reviewed"));
    actions.append(save, review);
    publicationWarning = createElement("p", "保存标注后，这份已发布文档会回到待复核状态。", "answer-meta");
    root.append(publicationWarning, fieldset, actions);
    savedForm = JSON.stringify(metadata());
    setMessage(annotation
      ? annotation.document_version !== current.version || annotation.document_content_hash !== current.content_hash
        ? "原标注属于旧版本。请核对字段，并从当前正文重新选择摘录。"
        : annotation.state === "reviewed" ? "当前标注已复核。" : "当前标注为草稿，核对后可复核。"
      : "填写制造标注并保存草稿。");
    updateControls();
  }

  async function submit(state) {
    if (!mutationAllowed() || (state === "reviewed" ? review.disabled : save.disabled)) return;
    const reviewNote = note.value.trim();
    const data = state === "reviewed" ? annotation.data : metadata();
    if (!reviewNote) return setMessage("请填写制造标注说明。", true);
    if (identityFields.some(key => !data[key])) return setMessage("请填写文件系列编号、文件编号和业务版次。", true);
    if (data.scope_kind !== "company" && (!data.product_models.length || !data.operation_codes.length)) {
      return setMessage("请填写适用的产品型号和工序代码。", true);
    }
    if (data.scope_kind === "work_order" && !data.work_order_ids.length) {
      return setMessage("请填写适用的工单号。", true);
    }
    if (!data.source_anchors.length) return setMessage("请至少引用一段原文。", true);
    busy = true;
    setBusy(true);
    updateControls();
    try {
      const { data: result } = await api(endpoint, { method: "PUT", body: JSON.stringify({
        expected_document_version: current.version, expected_revision: revision, state, metadata: data,
        review_note: reviewNote,
      }) });
      if (!valid() || !updateFromServer(result)) return;
      savedForm = JSON.stringify(metadata());
      setMessage(state === "reviewed" ? "制造标注已复核，可以确认发布。" : "标注草稿已保存，请核对后复核。");
    } catch (error) {
      if (!valid()) return;
      if (error.status === 409) {
        stale = true;
        onStale();
        setMessage("文档版本或标注已变化，请关闭并重新打开复核窗口。", true);
      } else {
        setMessage(error.message, true);
      }
    } finally {
      busy = false;
      if (valid()) { setBusy(false); updateControls(); }
    }
  }

  function load() {
    if (pending || loaded || stale || !valid()) return pending;
    retry.hidden = true;
    setMessage("正在加载制造适用性标注…");
    pending = (async () => {
      try {
        const { data } = await api(endpoint);
        if (!valid() || !updateFromServer(data)) return;
        loaded = true;
        renderForm();
      } catch (error) {
        if (valid()) { setMessage(error.message, true); retry.hidden = false; }
      } finally {
        pending = null;
      }
    })();
    return pending;
  }

  async function addAnchor(chunk, selected) {
    if (!mutationAllowed()) return;
    root.open = true;
    await load();
    if (!mutationAllowed() || !fieldset) return;
    const quote = (selected || chunk.content).trim();
    const inChunk = chunk.content.includes(quote);
    const parent = inChunk ? null : chunk.parent;
    if (!quote || [...quote].length > 4000 || (!inChunk && !parent?.content.includes(quote))) {
      setMessage("请选择当前分块或父块中不超过 4,000 字的原文。", true);
      return;
    }
    try {
      const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(quote));
      if (!mutationAllowed() || anchors.some(anchor => anchor.chunk_id === chunk.id && anchor.quote === quote)) return;
      if (anchors.length >= 8) return setMessage("最多添加 8 段原文摘录。", true);
      const hash = Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, "0")).join("");
      anchors.push({ chunk_id: chunk.id, vector_generation: chunk.vector_generation,
        chunk_content_hash: chunk.content_hash, quote, quote_sha256: hash,
        ...(parent ? { parent_id: parent.id, parent_content_hash: parent.content_hash } : {}) });
      renderAnchors();
      updateControls();
      setMessage("已加入原文摘录。保存标注草稿后复核。");
    } catch (error) { if (valid()) setMessage(error.message, true); }
  }

  retry.addEventListener("click", load);
  root.addEventListener("toggle", () => { if (root.open) return load(); });
  if (doc.manufacturing_review_required) { root.open = true; void load(); }
  return { element: root, addAnchor, load };
}
