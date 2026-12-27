const pageSize = 5;
const offsets = { articles: 0, jobs: 0, history: 0, accounts: 0 };
const endpoints = {
    articles: "/posts",
    jobs: "/publish-jobs",
    history: "/publish-history",
    accounts: "/accounts",
};
let loading = false;
let selectedArticleId = null;
let detailBusy = false;
let generationHistoryRequest = 0;
let schedulingAccounts = [];
let schedulingAccountsError = "";
const disconnectingAccounts = new Set();
const unavailableAccounts = new Set();

function element(tag, text, className) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (className) node.className = className;
    return node;
}

function render(kind, rows) {
    const container = document.getElementById(kind);
    container.replaceChildren();

    if (rows.length === 0) {
        container.append(element("p", "No items on this page."));
    }

    for (const row of rows) {
        const card = document.createElement("article");

        if (kind === "articles") {
            card.append(
                element("h3", `Article #${row.id}`),
                element("p", row.preview),
                element("p", row.source_url || "Pasted Markdown", "meta"),
            );
            const openButton = element("button", "Open article");
            openButton.type = "button";
            openButton.addEventListener("click", () => openArticle(row.id));
            card.append(openButton);
        } else if (kind === "jobs") {
            const date = new Date(row.scheduled_at);
            card.append(
                element("h3", `Job #${row.id} · ${row.status.replaceAll("_", " ")}`),
                element("p", row.text),
                element(
                    "p",
                    `${row.platform} · adapter: ${row.adapter} · ${date.toLocaleString()}`,
                    "meta",
                ),
            );
        }

        if (
            kind === "jobs" && ["failed", "needs_reconciliation", "blocked_configuration"].includes(row.status)
        ) {
            addReconciliationForm(card, row);
            if (row.status === "blocked_configuration") {
                card.append(element("p", row.next_attempt_at
                    ? `Next configuration retry: ${new Date(row.next_attempt_at).toLocaleString()}`
                    : "Configuration retries paused. Correct settings before resuming.", "meta"));
                if (!row.next_attempt_at) {
                    const resume = element("button", "Resume publishing retries");
                    resume.type = "button";
                    resume.addEventListener("click", () => resumeRetryCycle(
                        `/publish-jobs/${row.id}/resume`, resume, "message", ["jobs", "history"],
                    ));
                    card.append(resume);
                }
            }
        }

        if (kind === "history") {
            renderHistoryCard(card, row);
        }

        if (kind === "accounts") {
            card.append(
                element("h3", `@${row.username}`),
                element("p", row.server_url, "meta"),
                element(
                    "p",
                    `Account #${row.id} · Connected ${new Date(row.connected_at).toLocaleString()}`,
                    "meta",
                ),
            );
            const status = row.connection_status;
            card.append(element("p", `Status: ${status.replaceAll("_", " ")}`, "meta"));
            if (status === "active" || status === "revocation_pending") {
                if (status === "revocation_pending") {
                    card.append(element("p", `Revocation attempts: ${row.revocation_attempts ?? 0}/5 · ` +
                        (row.revocation_paused ? "Paused" + (row.revocation_next_attempt_at
                            ? ` · Provider cooldown: ${new Date(row.revocation_next_attempt_at).toLocaleString()}` : "") : row.revocation_next_attempt_at
                            ? `Next retry: ${new Date(row.revocation_next_attempt_at).toLocaleString()}`
                            : "Refresh to check progress."), "meta"));
                }
                const button = element("button", status === "active" ?
                    "Disconnect" : row.revocation_paused ? "Resume disconnection retries" : "Retry disconnection");
                button.type = "button";
                button.dataset.disconnectAccount = String(row.id);
                button.disabled = disconnectingAccounts.has(row.id);
                button.addEventListener("click", () => row.revocation_paused
                    ? resumeRetryCycle(`/accounts/${row.id}/revocation/resume`, button, "connection-message", ["accounts"])
                    : disconnectAccount(row));
                card.append(button);
            }
        }

        if (kind === "jobs" || kind === "history") {
            card.append(element(
                "p",
                `Publishing account: ${
                    row.account_id == null
                        ? "Configured default"
                        : `Account #${row.account_id}`
                }`,
                "meta",
            ));
        }

        container.append(card);
    }

    document.getElementById(`${kind}-page`).textContent =
        `Page ${offsets[kind] / pageSize + 1}`;

    // Fetch one extra item to determine whether another page exists.
    document.getElementById(`${kind}-next`).dataset.hasMore =
        String(rows.hasMore);
}

function excludeSchedulingAccount(accountId) {
    unavailableAccounts.add(accountId);
    schedulingAccounts = schedulingAccounts.filter((account) => account.id !== accountId);
    for (const select of document.querySelectorAll('select[id^="publishing-account-"]')) {
        const wasSelected = select.value === String(accountId);
        for (const option of Array.from(select.options)) {
            if (option.value === String(accountId)) option.remove();
        }
        if (wasSelected) select.value = "__choose__";
    }
}

async function resumeRetryCycle(path, button, messageId, kinds) {
    if (!window.confirm("Resume a bounded retry cycle after correcting configuration or provider errors?")) return;
    button.disabled = true;
    const message = document.getElementById(messageId);
    try {
        await requestJson(path, { method: "POST" });
        if (message) {
            message.className = "";
            message.textContent = path.startsWith("/accounts/")
                ? "Retry cycle resumed. Click Retry disconnection when ready."
                : "Publishing retry cycle resumed. Keep the worker running.";
        }
        await refresh(kinds);
    } catch (error) {
        if (message) {
            message.className = "error";
            message.textContent = error.message;
        }
    } finally {
        button.disabled = false;
    }
}

async function disconnectAccount(account) {
    if (disconnectingAccounts.has(account.id)) return;
    if (!window.confirm(
        `Disconnect @${account.username}? This revokes its publishing authorization. ` +
        "Queued jobs using this account will be blocked before dispatch.",
    )) return;

    disconnectingAccounts.add(account.id);
    excludeSchedulingAccount(account.id);
    for (const button of document.querySelectorAll("[data-disconnect-account]")) {
        if (button.dataset.disconnectAccount === String(account.id)) button.disabled = true;
    }
    const message = document.getElementById("connection-message");
    message.className = "";
    message.textContent = "Disconnecting account…";
    try {
        await requestJson(`/accounts/${account.id}/disconnect`, { method: "POST" });
        message.textContent = "Account disconnected. Reconnect to publish with it again.";
    } catch (error) {
        message.className = "error";
        message.textContent = `${error.message} Refresh account status before retrying. ` +
            "This account has been removed from scheduling choices on this page.";
    } finally {
        disconnectingAccounts.delete(account.id);
        try {
            await load("accounts");
        } catch (error) {
            message.className = "error";
            message.textContent += ` ${error.message}`;
        }
        for (const button of document.querySelectorAll("[data-disconnect-account]")) {
            button.disabled = disconnectingAccounts.has(Number(button.dataset.disconnectAccount));
        }
        updateButtons();
    }
}

function renderHistoryCard(card, row) {
    const startedAt = new Date(row.started_at).toLocaleString();

    card.append(
        element("h3", `Job #${row.job_id} · ${row.outcome}`),
        element(
            "p",
            `${row.platform} · adapter: ${row.adapter} · ${startedAt}`,
            "meta",
        ),
        element(
            "p",
            `Attempt #${row.id} · Current job status: ${row.job_status.replaceAll("_", " ")}`,
            "meta",
        ),
    );

    if (row.error) {
        card.append(element("p", row.error));
    }
    if (row.original_error) {
        card.append(element("p", `Prior failure (before reconciliation): ${row.original_error}`, "meta"));
    }
    if (row.verification_checked_at) {
        card.append(element("p", `Provider verified: ${row.verification_checked_at}`, "meta"));
    }

    if (row.resolution) {
        card.append(element(
            "p",
            `Reconciled: ${row.resolution.replaceAll("_", " ")}`,
            "meta",
        ));
    }

    if (row.outcome === "success" && row.url) {
        try {
            const url = new URL(row.url, window.location.origin);
            if (["http:", "https:"].includes(url.protocol)) {
                const link = element("a", "View publication");
                link.href = url.href;
                link.target = "_blank";
                link.rel = "noopener noreferrer";
                card.append(link);
            }
        } catch {
            card.append(element("p", "Publication link unavailable.", "meta"));
        }
    }
}

async function loadPublishSummary() {
    const ids = [
        "summary-total",
        "summary-pending",
        "summary-processing",
        "summary-published",
        "summary-attention",
    ];
    const message = document.getElementById("summary-message");

    ids.forEach((id) => {
        document.getElementById(id).textContent = "—";
    });
    message.className = "";
    message.textContent = "Checking totals…";

    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 5000);

    try {
        const summary = await requestJson("/publish-summary", {
            cache: "no-store",
            signal: controller.signal,
        });

        const values = [
            summary.total,
            summary.by_status.pending,
            summary.by_status.processing,
            summary.by_status.published,
            summary.needs_attention,
        ];

        ids.forEach((id, index) => {
            document.getElementById(id).textContent = String(values[index]);
        });

        message.textContent =
            "Needs attention includes failed, ambiguous, and configuration-blocked jobs.";
    } catch (error) {
        message.textContent = `Could not load publishing totals. ${error.message}`;
        message.className = "error";
        throw new Error(message.textContent);
    } finally {
        clearTimeout(timeout);
    }
}

async function load(kind) {
    const parameters = new URLSearchParams({
        limit: String(pageSize + 1),
        offset: String(offsets[kind]),
    });

    if (kind === "jobs") {
        const status = document.getElementById("job-status").value;
        if (status) parameters.set("status", status);
    }

    let data;
    try {
        data = await requestJson(`${endpoints[kind]}?${parameters}`, {
            cache: "no-store",
        });
    } catch (error) {
        throw new Error(`Could not load ${kind}. ${error.message}`);
    }
    const rows = data.slice(0, pageSize);
    rows.hasMore = data.length > pageSize;
    render(kind, rows);
}

function updateButtons() {
    document.getElementById("refresh").disabled = loading;
    document.getElementById("job-status").disabled = loading;
    for (const kind of Object.keys(offsets)) {
        document.getElementById(`${kind}-prev`).disabled =
            loading || offsets[kind] === 0;

        const next = document.getElementById(`${kind}-next`);
        next.disabled = loading || next.dataset.hasMore !== "true";
    }
}

async function refresh(kinds = Object.keys(offsets)) {
    if (loading) return;

    loading = true;
    updateButtons();

    const message = document.getElementById("message");
    message.className = "";
    message.textContent = "Loading…";

    const results = await Promise.allSettled([
        ...kinds.map(load),
        loadSystemStatus(),
        loadPublishSummary(),
        selectedArticleId !== null && !detailBusy ? loadGenerationUsage(selectedArticleId) : Promise.resolve(),
    ]);
    const errors = results
        .filter((result) => result.status === "rejected")
        .map((result) => result.reason.message);

    message.textContent = errors.length ? errors.join(" ") : "Updated.";
    message.className = errors.length ? "error" : "";

    loading = false;
    updateButtons();
}

document.getElementById("refresh").addEventListener("click", () => refresh());

for (const kind of Object.keys(offsets)) {
    for (const [direction, change] of[["prev", -pageSize], ["next", pageSize]]) {
        document.getElementById(`${kind}-${direction}`).addEventListener(
            "click",
            () => {
                if (loading) return;
                offsets[kind] = Math.max(0, offsets[kind] + change);
                refresh([kind]);
            },
        );
    }
}

refresh();

const articleForm = document.getElementById("article-form");
const inputType = document.getElementById("input-type");
const markdownInput = document.getElementById("article-markdown");
const urlInput = document.getElementById("article-url");
const saveButton = document.getElementById("save-article");
const saveMessage = document.getElementById("save-message");

function updateInputType() {
    const useUrl = inputType.value === "url";

    document.getElementById("markdown-field").hidden = useUrl;
    document.getElementById("url-field").hidden = !useUrl;

    markdownInput.disabled = useUrl;
    markdownInput.required = !useUrl;

    urlInput.disabled = !useUrl;
    urlInput.required = useUrl;
}

inputType.addEventListener("change", updateInputType);
updateInputType();

articleForm.addEventListener("submit", async(event) => {
    event.preventDefault();
    if (saveButton.disabled) return;

    const useUrl = inputType.value === "url";
    const value = (useUrl ? urlInput.value : markdownInput.value).trim();

    saveMessage.className = "";

    if (!value) {
        saveMessage.textContent = "Enter article content or a URL.";
        saveMessage.className = "error";
        return;
    }

    saveButton.disabled = true;
    inputType.disabled = true;
    markdownInput.disabled = true;
    urlInput.disabled = true;
    saveMessage.textContent = useUrl ?
        "Fetching and saving article…" :
        "Saving article…";

    try {
        const result = await requestJson("/posts", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(useUrl ? { url: value } : { markdown: value }),
        });

        articleForm.reset();
        saveMessage.textContent = `Article #${result.id} saved.`;
        offsets.articles = 0;
        await refresh(["articles"]);
    } catch (error) {
        saveMessage.textContent = error.message;
        saveMessage.className = "error";
    } finally {
        saveButton.disabled = false;
        inputType.disabled = false;
        updateInputType();
    }
});


const detailSection = document.getElementById("article-detail");
const generateButton = document.getElementById("generate-drafts");
const draftMessage = document.getElementById("draft-message");
const draftsContainer = document.getElementById("drafts");

async function requestJson(url, options = {}) {
    const controller = new AbortController();
    const callerSignal = options.signal;
    const cancelFromCaller = () => controller.abort();
    let reference = "";

    if (callerSignal) {
        if (callerSignal.aborted) {
            controller.abort();
        } else {
            callerSignal.addEventListener("abort", cancelFromCaller, { once: true });
        }
    }

    const timeout = setTimeout(() => controller.abort(), 30000);

    try {
        const response = await fetch(url, {
            ...options,
            signal: controller.signal,
        });
        const requestId = response.headers.get("X-Request-ID");
        reference = requestId ? ` Request ID: ${requestId}` : "";
        const result = await response.json().catch(() => null);

        if (!response.ok) {
            let detail = `Request failed (HTTP ${response.status}).`;

            if (result && typeof result.detail === "string") {
                detail = result.detail;
            } else if (result && result.detail) {
                detail += ` ${JSON.stringify(result.detail)}`;
            }

            throw new Error(detail + reference);
        }

        if (result === null) {
            throw new Error("The server returned an invalid JSON response." + reference);
        }

        return result;
    } catch (error) {
        if (controller.signal.aborted) {
            throw new Error(
                "Request timed out or was cancelled. Reload to check whether the action completed before retrying."
                + reference,
            );
        }
        throw error;
    } finally {
        clearTimeout(timeout);
        if (callerSignal) {
            callerSignal.removeEventListener("abort", cancelFromCaller);
        }
    }
}

async function loadSchedulingAccounts() {
    schedulingAccounts = [];
    schedulingAccountsError = "";

    try {
        const accounts = [];
        let offset = 0;

        while (true) {
            const page = await requestJson(
                `/accounts?limit=100&offset=${offset}`,
                { cache: "no-store" },
            );

            accounts.push(...page);
            if (page.length < 100) break;
            offset += 100;
        }

        schedulingAccounts = accounts;
    } catch (error) {
        schedulingAccountsError = error.message;
    }
}

function renderDrafts(drafts) {
    draftsContainer.replaceChildren();

    for (const draft of drafts) {
        const card = document.createElement("article");

        card.append(
            element("h3", `${draft.platform} · ${draft.status}`),
            element("p", `Variant #${draft.id}`, "meta"),
        );

        if (["draft", "approved", "rejected"].includes(draft.status)) {
            const label = element("label", "Caption");
            label.htmlFor = `caption-${draft.id}`;

            const editor = document.createElement("textarea");
            editor.id = `caption-${draft.id}`;
            editor.rows = 6;
            editor.value = draft.text;

            const count = element(
                "p",
                `${editor.value.length} characters`,
                "meta",
            );

            editor.addEventListener("input", () => {
                count.textContent = `${editor.value.length} characters`;
            });

            const actions = document.createElement("div");
            actions.className = "draft-actions";

            const save = element("button", "Save changes");
            save.type = "button";
            save.addEventListener("click", () => {
                const text = editor.value.trim();

                if (!text) {
                    draftMessage.textContent = "Caption must contain text.";
                    draftMessage.className = "error";
                    return;
                }

                updateDraft(
                    drafts,
                    `/variants/${draft.id}`, {
                        method: "PATCH",
                        headers: { "Content-Type": "application/json" },
                        body: JSON.stringify({ text }),
                    },
                    "Caption saved. Fresh approval is required.",
                );
            });
            actions.append(save);

            if (draft.status === "draft") {
                for (const [decision, label] of[
                        ["approve", "Approve"], ["reject", "Reject"],
                    ]) {
                    const button = element("button", label);
                    button.type = "button";

                    button.addEventListener("click", () => {
                        if (editor.value !== draft.text) {
                            draftMessage.textContent =
                                "Save your caption changes before reviewing.";
                            draftMessage.className = "error";
                            return;
                        }

                        updateDraft(
                            drafts,
                            `/variants/${draft.id}/${decision}`, { method: "POST" },
                            decision === "approve" ?
                            "Draft approved." :
                            "Draft rejected. Edit and save it to request fresh approval.",
                        );
                    });

                    actions.append(button);
                }
            }

            card.append(label, editor, count, actions);

            if (draft.status === "approved") {
                let accountSelect = null;

                if (draft.platform === "mastodon") {
                    const accountLabel = element("label", "Publishing account");
                    accountLabel.htmlFor = `publishing-account-${draft.id}`;

                    accountSelect = document.createElement("select");
                    accountSelect.id = `publishing-account-${draft.id}`;

                    const placeholder = new Option("Choose publishing account", "__choose__");
                    placeholder.disabled = true;
                    placeholder.selected = true;

                    accountSelect.append(
                        placeholder,
                        new Option("Configured default (static token or mock)", ""),
                    );

                    for (const account of schedulingAccounts) {
                        if (account.platform === "mastodon" &&
                            account.connection_status === "active" &&
                            !unavailableAccounts.has(account.id)) {
                            accountSelect.append(new Option(
                                `@${account.username} · ${account.server_url} · #${account.id}`,
                                String(account.id),
                            ));
                        }
                    }

                    card.append(accountLabel, accountSelect);

                    if (schedulingAccountsError) {
                        accountSelect.disabled = true;
                        card.append(element(
                            "p",
                            `Could not load accounts. Reopen the article to retry. ${schedulingAccountsError}`,
                            "meta",
                        ));
                    }
                }

                const scheduleLabel = element("label", "Publish date and time");
                scheduleLabel.htmlFor = `schedule-${draft.id}`;

                const scheduleTime = document.createElement("input");
                scheduleTime.id = `schedule-${draft.id}`;
                scheduleTime.type = "datetime-local";
                scheduleTime.step = "60";

                const scheduleButton = element("button", "Schedule");
                scheduleButton.type = "button";

                const scheduleNote = element(
                    "p",
                    draft.platform === "mastodon" ?
                    "Uses local time. Connected accounts require the Mastodon adapter." :
                    "Uses local time. The saved publisher adapter handles publication.",
                    "meta",
                );

                scheduleButton.addEventListener("click", () => {
                    if (editor.value !== draft.text) {
                        draftMessage.textContent =
                            "Save caption changes and approve them before scheduling.";
                        draftMessage.className = "error";
                        return;
                    }

                    scheduleDraft(draft, scheduleTime, card, accountSelect);
                });

                card.append(
                    scheduleLabel,
                    scheduleTime,
                    scheduleNote,
                    scheduleButton,
                );
            }

        } else {
            card.append(element("p", draft.text));
        }

        draftsContainer.append(card);
    }

    generateButton.disabled = drafts.length > 0;
}

async function updateDraft(drafts, url, options, successMessage) {
    if (detailBusy) return;

    detailBusy = true;
    draftMessage.className = "";
    draftMessage.textContent = "Saving…";

    const controls = Array.from(
        draftsContainer.querySelectorAll("button, textarea, input, select"),
    );
    const previousStates = controls.map((control) => control.disabled);
    controls.forEach((control) => {
        control.disabled = true;
    });

    try {
        const updated = await requestJson(url, options);

        // Preserve any unsaved captions in the other cards.
        const unsaved = new Map();
        for (const draft of drafts) {
            const editor = document.getElementById(`caption-${draft.id}`);
            if (editor && draft.id !== updated.id) {
                unsaved.set(draft.id, editor.value);
            }
        }

        renderDrafts(
            drafts.map((draft) => draft.id === updated.id ? updated : draft),
        );

        for (const [id, text] of unsaved) {
            const editor = document.getElementById(`caption-${id}`);
            if (editor) {
                editor.value = text;
                editor.dispatchEvent(new Event("input"));
            }
        }

        draftMessage.textContent = successMessage;
    } catch (error) {
        draftMessage.textContent = error.message;
        draftMessage.className = "error";
    } finally {
        controls.forEach((control, index) => {
            control.disabled = previousStates[index];
        });
        detailBusy = false;
    }
}

async function loadGenerationHistory(postId, offset = 0) {
    if (selectedArticleId !== postId) return;

    const requestId = ++generationHistoryRequest;
    const container = document.getElementById("generation-history");
    container.replaceChildren(element("p", "Loading attempts…"));

    try {
        const rows = await requestJson(
            `/posts/${postId}/generation-history?limit=${pageSize + 1}&offset=${offset}`,
            { cache: "no-store" },
        );

        if (
            selectedArticleId !== postId ||
            requestId !== generationHistoryRequest
        ) return;

        container.replaceChildren();

        if (rows.length === 0) {
            container.append(element("p", "No attempts on this page."));
        }

        const tokenText = (value) =>
            value == null ? "Unknown" : value.toLocaleString();

        for (const row of rows.slice(0, pageSize)) {
            const card = document.createElement("article");
            card.append(
                element("h4", `Attempt #${row.id} · ${(row.generation_outcome ?? "unknown").replaceAll("_", " ")}`),
                element("p", row.provider, "meta"),
                element("p", `Cost tracking: ${row.status}`, "meta"),
                element(
                    "p",
                    row.charged_micro_usd == null
                        ? `Cost unknown · Reservation held: $${(row.reserved_micro_usd / 1000000).toFixed(6)}`
                        : `Recorded cost estimate: $${(row.charged_micro_usd / 1000000).toFixed(6)} · Basis: ${(row.cost_basis ?? "unknown").replaceAll("_", " ")}` +
                          (row.charged_micro_usd > row.reserved_micro_usd ? " · Exceeded reservation" : ""),
                    "meta",
                ),
                element(
                    "p",
                    `Started: ${row.created_at} UTC` +
                    (row.finished_at ? ` · Finished: ${row.finished_at} UTC` : ""),
                    "meta",
                ),
                element(
                    "p",
                    `Input: ${tokenText(row.input_tokens)} · ` +
                    `Output: ${tokenText(row.output_tokens)} · ` +
                    `Thinking: ${tokenText(row.thinking_tokens)}`,
                ),
            );
            container.append(card);
        }

        const navigation = document.createElement("nav");
        navigation.setAttribute("aria-label", "Generation attempt pages");
        const previous = element("button", "Previous");
        previous.type = "button";
        previous.disabled = offset === 0;
        previous.addEventListener("click", () => {
            loadGenerationHistory(postId, Math.max(0, offset - pageSize));
        });

        const next = element("button", "Next");
        next.type = "button";
        next.disabled = rows.length <= pageSize;
        next.addEventListener("click", () => {
            loadGenerationHistory(postId, offset + pageSize);
        });

        navigation.append(
            previous,
            element("span", `Page ${offset / pageSize + 1}`),
            next,
        );
        container.append(navigation);
    } catch (error) {
        if (
            selectedArticleId !== postId ||
            requestId !== generationHistoryRequest
        ) return;

        container.replaceChildren(element(
            "p",
            `Could not load generation attempts. ${error.message}`,
            "error",
        ));
    }
}

async function loadGenerationUsage(postId) {
    const panel = document.getElementById("generation-usage");
    const usd = (amount) => `$${(amount / 1000000).toFixed(6)}`;
    if (selectedArticleId !== postId) return;
    panel.className = "";
    panel.textContent = "Checking generation usage…";
    try {
        const usage = await requestJson(`/posts/${postId}/generation-usage`, { cache: "no-store" });
        if (selectedArticleId !== postId) return;
        panel.textContent = `Budget: ${usd(usage.budget_micro_usd)} · ` +
            `Estimated spent: ${usd(usage.spent_micro_usd)} · Reserved: ${usd(usage.reserved_micro_usd)} · ` +
            `Remaining: ${usd(usage.remaining_micro_usd)} · Generations: ${usage.generation_count} · ` +
            `Uncertain: ${usage.uncertain_count}`;
        const tokens = usage.token_usage;
        const displayTokens = (value) =>
            value == null ? "Unknown" : value.toLocaleString();

        panel.textContent +=
            ` · Input tokens: ${displayTokens(tokens.input_tokens)}` +
            ` · Output tokens: ${displayTokens(tokens.output_tokens)}` +
            ` · Thinking tokens: ${displayTokens(tokens.thinking_tokens)}` +
            ` · Token reports: ${tokens.reported_generations}` +
            ` · Gemini attempts without metadata: ${tokens.missing_generations}`;
        const attempts = usage.ai_attempts;
        panel.textContent +=
            ` · AI attempts: ${attempts.used}/${attempts.limit}` +
            ` · AI attempts remaining: ${attempts.remaining}`;

        if (attempts.remaining === 0) {
            panel.textContent += " · AI attempt limit reached for this article.";
        }
    } catch (error) {
        if (selectedArticleId !== postId) return;
        panel.className = "error";
        panel.textContent = `Could not load generation usage. ${error.message}`;
    } finally {
        if (selectedArticleId === postId) {
            await loadGenerationHistory(postId);
        }
    }
}

async function openArticle(postId) {
    if (detailBusy) return;

    detailBusy = true;
    selectedArticleId = null;
    generateButton.disabled = true;
    detailSection.hidden = false;

    document.getElementById("detail-heading").textContent =
        `Article #${postId}`;
    document.getElementById("detail-source").textContent = "";
    document.getElementById("detail-content").textContent = "";
    draftsContainer.replaceChildren();
    document.getElementById("generation-usage").textContent = "";
    generationHistoryRequest++;
    document.getElementById("generation-history").replaceChildren();

    draftMessage.className = "";
    draftMessage.textContent = "Loading article and drafts…";

    try {
        const [post, drafts] = await Promise.all([
            requestJson(`/posts/${postId}`),
            requestJson(`/posts/${postId}/variants`),
            loadSchedulingAccounts(),
        ]);

        document.getElementById("detail-source").textContent =
            post.source_url || "Pasted Markdown";
        document.getElementById("detail-content").textContent = post.markdown;

        selectedArticleId = postId;
        await loadGenerationUsage(postId);
        renderDrafts(drafts);
        draftMessage.textContent = drafts.length ?
            `Loaded ${drafts.length} existing drafts.` :
            "Ready to generate platform drafts.";

        detailSection.scrollIntoView({ behavior: "smooth", block: "start" });
    } catch (error) {
        draftMessage.textContent = error.message;
        draftMessage.className = "error";
    } finally {
        detailBusy = false;
    }
}

generateButton.addEventListener("click", async() => {
    if (detailBusy || selectedArticleId === null) return;

    detailBusy = true;
    generateButton.disabled = true;
    draftMessage.className = "";
    draftMessage.textContent = "Generating drafts…";

    let drafts = null;
    try {
        drafts = await requestJson(
            `/posts/${selectedArticleId}/variants`, { method: "POST" },
        );
    } catch (error) {
        draftMessage.textContent =
            `${error.message} Reopen the article to check saved drafts before retrying.`;
        draftMessage.className = "error";
    } finally {
        await loadGenerationUsage(selectedArticleId);
        detailBusy = false;
        if (drafts !== null) {
            renderDrafts(drafts);
            draftMessage.textContent = `Generated ${drafts.length} platform drafts.`;
        }
    }
});

async function scheduleDraft(draft, timeInput, card, accountSelect = null) {
    if (detailBusy) return;

    draftMessage.className = "";

    const date = new Date(timeInput.value);

    if (!timeInput.value || Number.isNaN(date.getTime())) {
        draftMessage.textContent = "Choose a valid publish date and time.";
        draftMessage.className = "error";
        return;
    }

    if (date.getTime() <= Date.now()) {
        draftMessage.textContent = "Publish time must be in the future.";
        draftMessage.className = "error";
        return;
    }

    const scheduleBody = {
        scheduled_at: date.toISOString(),
    };

    if (draft.platform === "mastodon") {
        if (
            !accountSelect ||
            accountSelect.disabled ||
            accountSelect.value === "__choose__"
        ) {
            draftMessage.textContent = "Choose a publishing account first.";
            draftMessage.className = "error";
            return;
        }

        if (accountSelect.value !== "") {
            const accountId = Number(accountSelect.value);

            if (!Number.isSafeInteger(accountId) || accountId <= 0) {
                draftMessage.textContent = "Invalid publishing account.";
                draftMessage.className = "error";
                return;
            }

            scheduleBody.account_id = accountId;
        }
    }

    detailBusy = true;
    draftMessage.textContent = "Scheduling…";

    const controls = Array.from(
        draftsContainer.querySelectorAll("button, textarea, input, select"),
    );
    const previousStates = controls.map((control) => control.disabled);
    controls.forEach((control) => {
        control.disabled = true;
    });

    let scheduled = false;

    try {
        const job = await requestJson(`/variants/${draft.id}/schedule`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(scheduleBody),
        });

        scheduled = true;

        card.append(
            element(
                "p",
                `Job #${job.id} scheduled for ${date.toLocaleString()} · adapter: ${job.adapter} · account: ${job.account_id ?? "configured default"}`,
                "meta",
            ),
        );

        draftMessage.textContent =
            `Variant #${draft.id} scheduled. Keep the application and worker running.`;

        offsets.jobs = 0;
        await refresh(["jobs"]);
    } catch (error) {
        draftMessage.textContent = error.message;
        draftMessage.className = "error";
    } finally {
        controls.forEach((control, index) => {
            control.disabled = previousStates[index];
        });

        if (scheduled) {
            card.querySelectorAll("button, textarea, input, select").forEach((control) => {
                control.disabled = true;
            });
        }

        detailBusy = false;
    }
}

document.getElementById("job-status").addEventListener("change", () => {
    offsets.jobs = 0;
    refresh(["jobs"]);
});

function addReconciliationForm(card, job) {
    const form = document.createElement("form");
    const fields = document.createElement("fieldset");
    const legend = element("legend", "Resolve publishing outcome");

    const resolutionLabel = element("label", "Verified outcome");
    resolutionLabel.htmlFor = `resolution-${job.id}`;

    const resolution = document.createElement("select");
    resolution.id = `resolution-${job.id}`;

    resolution.append(new Option("Confirmed not published", "not_published"));

    if (job.status !== "blocked_configuration" || job.adapter === "mastodon") {
        resolution.append(new Option("Confirmed published", "published"));
    }

    const publishedDetails = document.createElement("div");

    const postLabel = element("label", "Provider post ID");
    postLabel.htmlFor = `provider-post-${job.id}`;

    const postId = document.createElement("input");
    postId.id = `provider-post-${job.id}`;
    postId.type = "text";

    const urlLabel = element("label", "Publication URL");
    urlLabel.htmlFor = `publication-url-${job.id}`;

    const url = document.createElement("input");
    url.id = `publication-url-${job.id}`;
    url.type = "url";
    url.placeholder = "https://your-server.example/@account/post-id";

    publishedDetails.append(postLabel, postId, urlLabel, url);

    const confirmationLabel = document.createElement("label");
    confirmationLabel.className = "confirmation";

    const confirmation = document.createElement("input");
    confirmation.type = "checkbox";
    confirmation.required = true;

    confirmationLabel.append(
        confirmation,
        document.createTextNode(
            " I checked the provider and confirmed this outcome.",
        ),
    );

    const submit = element("button", "Record resolution");
    submit.type = "submit";

    const feedback = element("p", "");
    feedback.setAttribute("role", "status");
    feedback.setAttribute("aria-live", "polite");

    function updateResolution() {
        const published = resolution.value === "published";
        publishedDetails.hidden = !published;
        postId.disabled = !published;
        postId.required = published;
        url.disabled = !published;
        url.required = published;
        confirmation.checked = false;
    }

    resolution.addEventListener("change", updateResolution);
    updateResolution();

    fields.append(
        legend,
        element(
            "p",
            "Record the verified result. This does not send a new post.",
            "meta",
        ),
        resolutionLabel,
        resolution,
        publishedDetails,
        confirmationLabel,
        submit,
    );
    form.append(fields, feedback);
    if (job.adapter === "mastodon") {
        fields.append(element(
            "p",
            "Mastodon jobs can be marked not published only when every dispatch " +
            "has confirmed no-publication evidence. Published resolutions are checked " +
            "with the provider and can override an earlier rejection. Keep uncertain outcomes blocked.",
            "meta",
        ));
    }
    card.append(form);

    let saving = false;

    form.addEventListener("submit", async(event) => {
        event.preventDefault();
        if (saving) return;

        const body = { resolution: resolution.value };

        if (resolution.value === "published") {
            if (!postId.value.trim()) {
                feedback.textContent = "Enter the provider post ID.";
                return;
            }

            body.provider_post_id = postId.value.trim();
            body.url = url.value.trim();
        }

        saving = true;
        fields.disabled = true;
        feedback.textContent = "Recording resolution…";

        try {
            await requestJson(`/publish-jobs/${job.id}/reconcile`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body),
            });

            feedback.textContent = "Resolution recorded.";
            offsets.history = 0;
            await refresh(["jobs", "history"]);
        } catch (error) {
            feedback.textContent = error.message;
            fields.disabled = false;
        } finally {
            saving = false;
        }
    });
}

async function loadSystemStatus() {
    const checks = [{
            id: "api-status",
            path: "/health",
            expected: "ok",
            healthyText: "Available",
        },
        {
            id: "database-status",
            path: "/ready",
            expected: "ready",
            healthyText: "Ready",
        },
        {
            id: "worker-status",
            path: "/worker-health",
            expected: "active",
            healthyText: "Active",
        },
    ];

    await Promise.all(checks.map(async(check) => {
        const indicator = document.getElementById(check.id);
        indicator.textContent = "Checking…";
        indicator.dataset.state = "checking";

        const controller = new AbortController();
        const timeout = setTimeout(() => controller.abort(), 5000);

        try {
            const response = await fetch(check.path, {
                signal: controller.signal,
                cache: "no-store",
            });
            const result = await response.json();

            if (response.ok && result.status === check.expected) {
                indicator.textContent = check.healthyText;
                indicator.dataset.state = "healthy";
            } else {
                indicator.textContent =
                    result.status === "no_recent_heartbeat" ?
                    "No recent heartbeat" :
                    "Unavailable";
                indicator.dataset.state = "unhealthy";
            }
        } catch {
            indicator.textContent = "Could not check";
            indicator.dataset.state = "unhealthy";
        } finally {
            clearTimeout(timeout);
        }
    }));
}

const oauthResultUrl = new URL(window.location.href);

if (oauthResultUrl.searchParams.get("mastodon") === "connected") {
    document.getElementById("connection-message").textContent =
        "Mastodon account connected.";

    oauthResultUrl.searchParams.delete("mastodon");
    window.history.replaceState(
        window.history.state,
        "",
        oauthResultUrl.pathname + oauthResultUrl.search + oauthResultUrl.hash,
    );
}
