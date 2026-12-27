/** @file Draft presentation, validated HTMX autosave, and bulk disclosure enhancement. */

/** @type {WeakMap<HTMLFormElement, {saved: string, sent: Object|null, inFlight: boolean, pending: boolean, error: string}>} */
const saveStates = new WeakMap();

/**
 * Synchronize one editable subtitle without saving or replacing other drafts.
 * @param {HTMLFormElement} form - Source and proofread text for one subtitle.
 */
function syncProofread(form) {
    const changed = form.elements.namedItem("original").value !==
        form.elements.namedItem("reviewed").value;
    for (const input of form.querySelectorAll("[data-subtitle-text]")) {
        const preview = input.closest(".inline-proofread");
        preview.classList.toggle("is-dirty",
            input.value !== preview.querySelector("pre").textContent);
    }
    const status = form.querySelector("[data-proofreading-status]");
    status.dataset.proofreadingStatus = "unchanged";
    if (changed) status.dataset.proofreadingStatus = "changed";
    if (!changed) form.elements.namedItem("review_note").value = "";
    for (const field of form.querySelectorAll("[data-revision-note]")) {
        field.hidden = !changed;
    }
    if (window.htmx) form.classList.add("is-enhanced");
    syncSaveStatus(form);
}

/**
 * Initialize new fragments and restored history; safe to repeat on existing forms.
 * @param {Document|Element} root - Container owning the inserted subtitle rows.
 */
function syncReviewFields(root) {
    for (const input of root.querySelectorAll("textarea[name=original]")) {
        syncProofread(input.form);
    }
    const toggle = root.querySelector("[data-toggle-images]");
    if (toggle) {
        try {
            toggle.checked = sessionStorage.getItem("audit-images") === "true";
        } catch {
            // The native checkbox remains usable when storage is disabled.
        }
    }
}

document.addEventListener("change", event => {
    if (!event.target.matches("[data-toggle-images]")) return;
    try {
        sessionStorage.setItem("audit-images", String(event.target.checked));
    } catch {
        // Image visibility will last until the next workspace replacement.
    }
});

document.addEventListener("input", event => {
    const form = event.target.closest(".audit-row form");
    if (!form) return;
    const state = getSaveState(form);
    state.error = "";
    state.pending = false;
    if (event.target.matches("[data-subtitle-text]")) syncProofread(form);
    else syncSaveStatus(form);
});
document.addEventListener("htmx:load", event => {
    syncReviewFields(event.detail.elt);
});
document.addEventListener("htmx:historyRestore", () => syncReviewFields(document));
syncReviewFields(document);

/**
 * Read only persisted editable fields; ignore the CSRF token and version.
 * @param {HTMLFormElement} form - Subtitle edit form.
 * @returns {Object} Canonical field values used to distinguish newer drafts.
 */
function reviewValues(form) {
    const values = {};
    for (const name of ["original", "reviewed", "review_note", "notes", "finding"]) {
        values[name] = form.elements.namedItem(name).value.replace(/\r\n?/g, "\n");
    }
    values.proofreading_verified = form.elements.namedItem("proofreading_verified")
        .checked;
    values.verified = form.elements.namedItem("verified").checked;
    return values;
}

/**
 * Retain request state without keeping detached forms alive.
 * @param {HTMLFormElement} form - Subtitle edit form.
 * @returns {Object} Saved baseline and in-flight request state.
 */
function getSaveState(form) {
    if (!saveStates.has(form)) {
        saveStates.set(form, {
            saved: JSON.stringify(reviewValues(form)),
            sent: null,
            inFlight: false,
            pending: false,
            error: ""
        });
    }
    return saveStates.get(form);
}

/**
 * Detect drafts that workspace navigation must preserve.
 * @returns {boolean} Whether a subtitle has unsaved values or an active save.
 */
function hasReviewDrafts() {
    return Array.from(document.querySelectorAll(".audit-row form")).some(form => {
        const state = getSaveState(form);
        return state.inFlight || JSON.stringify(reviewValues(form)) !== state
            .saved;
    });
}

/**
 * Apply native constraints and accessible inline errors before any save.
 * @param {HTMLFormElement} form - Subtitle edit form.
 * @returns {string} First validation message, or an empty string when valid.
 */
function validateReviewForm(form) {
    const original = form.elements.namedItem("original");
    const reviewed = form.elements.namedItem("reviewed");
    const note = form.elements.namedItem("review_note");
    const auditNote = form.elements.namedItem("notes");
    auditNote.required = form.elements.namedItem("finding").value === "review";
    note.required = reviewed.value !== original.value;
    let textError = "";
    for (const text of [original, reviewed]) {
        let error = "";
        if (!text.value.trim()) error = text === original ?
            "Original text is required." : "Proofread text is required.";
        else if (text.value.length > 1000 || text.value.includes("\n\n")) {
            error = "Use up to 1,000 characters without blank lines.";
        }
        text.setCustomValidity(error);
        textError = textError || error;
    }
    let noteError = "";
    if (note.required && !note.value.trim()) noteError =
        "A note is required for changed text.";
    else if (note.value.length > 1000) noteError =
        "Use up to 1,000 characters for the note.";
    note.setCustomValidity(noteError);
    let auditError = "";
    if (auditNote.required && !auditNote.value.trim()) {
        auditError = "Audit notes are required when audit status is Review.";
    } else if (form.elements.namedItem("finding").value === "ok" && auditNote.value) {
        auditError = "Clear audit notes when audit status is OK.";
    }
    auditNote.setCustomValidity(auditError);
    for (const field of [original, reviewed, note, auditNote]) {
        if (field.validity.valid) field.removeAttribute("aria-invalid");
        else field.setAttribute("aria-invalid", "true");
    }
    return textError || noteError || auditError;
}

/**
 * Reflect validation, request progress, or an unsaved draft in the status indicator.
 * @param {HTMLFormElement} form - Subtitle edit form, never replaced by autosave.
 */
function syncSaveStatus(form) {
    const indicator = form.querySelector(".save-status");
    if (!indicator) return;
    const state = getSaveState(form);
    const invalid = validateReviewForm(form);
    showEditorSaveStatus(indicator, {
        error: state.error,
        invalid,
        busy: state.inFlight,
        unsaved: JSON.stringify(reviewValues(form)) !== state.saved ?
            "Unsaved changes — leave the field to save." : ""
    });
}

/**
 * Ask HTMX to save a valid changed form; coalesce edits during an active request.
 * @param {HTMLFormElement} form - Subtitle edit form.
 */
function requestReviewSave(form) {
    const state = getSaveState(form);
    if (state.inFlight) {
        state.pending = true;
        return;
    }
    if (validateReviewForm(form) || JSON.stringify(reviewValues(form)) === state
        .saved) {
        syncSaveStatus(form);
        return;
    }
    state.inFlight = true;
    state.error = "";
    syncSaveStatus(form);
    form.dispatchEvent(new Event("review:save", {
        bubbles: true
    }));
}

document.addEventListener("change", event => {
    const form = event.target.closest(".audit-row form");
    if (form && event.target.matches("select, input[type=checkbox]"))
        requestReviewSave(form);
});

guardEditorNavigation(
    hasReviewDrafts,
    "Save subtitle drafts before changing filters or opening another block."
);

document.addEventListener("htmx:beforeRequest", event => {
    const form = event.detail.elt;
    if (!form.matches(".audit-row form")) return;
    const state = getSaveState(form);
    state.sent = reviewValues(form);
    state.inFlight = true;
    syncSaveStatus(form);
});

document.addEventListener("htmx:beforeSwap", event => {
    // A superseded preview must not overwrite either side of a newer draft's diff.
    const input = event.detail.requestConfig.elt;
    if (!input.matches("[data-subtitle-text]")) return;
    for (const name of ["original", "reviewed"]) {
        if (input.form.elements.namedItem(name).value !==
            event.detail.requestConfig.parameters[name]) {
            event.detail.shouldSwap = false;
        }
    }
});

document.addEventListener("htmx:afterRequest", event => {
    const form = event.detail.elt;
    if (form.matches("[data-subtitle-text]")) {
        if (form.isConnected) syncProofread(form.form);
        return;
    }
    if (!form.matches(".audit-row form")) return;
    const state = getSaveState(form);
    const retry = state.pending;
    state.inFlight = false;
    state.pending = false;
    if (event.detail.xhr.status >= 200 && event.detail.xhr.status < 300 && state
        .sent) {
        const saved = {
            ...state.sent
        };
        const {
            dataset
        } = form.elements.namedItem("version");
        if (dataset.finding !== undefined) {
            const current = reviewValues(form);
            saved.finding = dataset.finding;
            saved.notes = JSON.parse(dataset.auditNote).replace(/\r\n?/g, "\n");
            saved.proofreading_verified = dataset.proofreadingVerified ===
                "true";
            saved.verified = dataset.verified === "true";
            // Accept server-side resets while keeping fields edited since submission.
            for (const name of ["finding", "notes"]) {
                if (current[name] === state.sent[name]) {
                    form.elements.namedItem(name).value = saved[name];
                }
            }
            for (const name of ["proofreading_verified", "verified"]) {
                if (current[name] === state.sent[name]) {
                    form.elements.namedItem(name).checked = saved[name];
                }
            }
        }
        state.saved = JSON.stringify(saved);
        // Updating defaults never replaces a focused textarea or its newer value.
        for (const name of ["original", "reviewed", "review_note", "notes"]) {
            form.elements.namedItem(name).defaultValue = saved[name];
        }
        state.error = "";
    } else {
        state.error =
            "Not saved — focus and leave a text field to retry. If this row changed elsewhere, reload first.";
    }
    state.sent = null;
    if (!form.isConnected) return;
    syncProofread(form);
    if (retry && !state.error) requestReviewSave(form);
});

// Row replacements and filtered block removals must retain newer subtitle drafts.
document.addEventListener("htmx:oobBeforeSwap", event => {
    const target = event.detail.target;
    if (!target.matches(".audit-row, .subtitle-block")) return;
    // Sibling insertions have a different ID from their anchor.
    const incoming = event.detail.fragment.firstElementChild;
    if (incoming && incoming.id !== target.id) return;
    for (const form of target.querySelectorAll("form")) {
        const state = getSaveState(form);
        const signature = JSON.stringify(reviewValues(form));
        if (signature !== state.saved && signature !== JSON.stringify(state
                .sent)) {
            event.detail.shouldSwap = false;
            state.error =
                "A related subtitle changed — reload before saving this draft.";
            syncSaveStatus(form);
        }
    }
});

// Blur commits text edits even when their change event is delayed by the browser.
document.addEventListener("focusout", event => {
    const form = event.target.closest(".audit-row form");
    if (form && event.target.matches("textarea")) requestReviewSave(form);
});
// Operations replace the workspace; preserve incomplete subtitle drafts.
document.addEventListener("submit", event => {
    if (!event.target.matches(
            "#proofreading form, #auditing form, [data-verify-visible], [data-reaudit], [data-reproofread]"
        )) return;
    if (!hasReviewDrafts()) return;
    event.preventDefault();
    event.stopImmediatePropagation();
    const message = document.querySelector("[data-operations-message]");
    message.hidden = false;
    message.textContent = "Save subtitle drafts before running an operation.";
    if (event.target.matches("#auditing form")) {
        document.querySelector("[data-auditing-message]").textContent = message
            .textContent;
    }
}, true);
