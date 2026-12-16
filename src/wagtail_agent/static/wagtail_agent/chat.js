/* The AI assistant chat: a Stimulus controller registered with the Wagtail admin's app.
 *
 * Sending a message POSTs it and reads the reply as server-sent events
 * (text as it is written, tool calls, usage). When the turn ends, the
 * conversation is reloaded from the server, so what is shown is what was saved
 * even if a proxy buffered the stream.
 */
(function () {
    "use strict";

    const { Controller } = window.StimulusModule;
    const md = window.wagtailAgentMarkdown;

    class AgentChat extends Controller {
        static targets = ["messages", "input", "submit", "usage", "list", "markdown", "empty", "delete", "card", "files", "picker"];
        static values = {
            sendUrl: String,
            messagesUrl: String,
            conversation: String,
            budget: Number,
            uploadUrl: String,
        };

        connect() {
            this.strings = JSON.parse(document.getElementById("wa-chat-strings").textContent);
            this.busy = false;
            this.attachments = [];
            this.renderMarkdown();
            this.scrollToEnd();
            this.direction();
            if (this.hasInputTarget && !this.inputTarget.disabled) this.inputTarget.focus();
        }

        renderMarkdown() {
            this.markdownTargets.forEach((element) => {
                if (element.dataset.rendered) return;
                element.dataset.source = element.textContent;
                element.innerHTML = md.render(element.dataset.source);
                element.dataset.rendered = "1";
            });
        }

        scrollToEnd() {
            this.messagesTarget.scrollTop = this.messagesTarget.scrollHeight;
        }

        // An empty box follows the admin's direction (so the placeholder reads right);
        // typed text follows its own language.
        direction() {
            this.inputTarget.dir = this.inputTarget.value ? "auto" : document.documentElement.dir || "ltr";
        }

        keydown(event) {
            if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
                event.preventDefault();
                if (!this.busy) this.send(event);
            }
        }

        suggest(event) {
            this.inputTarget.value = event.currentTarget.textContent.trim();
            this.direction();
            this.send(event);
        }

        // --- sending ------------------------------------------------------------

        async send(event) {
            event.preventDefault();
            if (this.busy) {
                this.stop();
                return;
            }
            const text = this.inputTarget.value.trim();
            if (!text) return;
            if (this.attachments.some((a) => !a.id && !a.error)) {
                this.appendError(this.strings.waitUploads);
                return;
            }
            const files = this.attachments.filter((a) => a.id);
            this.inputTarget.value = "";
            this.direction();
            if (this.hasEmptyTarget) this.emptyTarget.remove();
            this.appendUser(text, files);
            const body = new FormData();
            body.append("message", text);
            body.append("conversation", this.conversationValue || "");
            files.forEach((a) => body.append("attachments", a.id));
            this.attachments = [];
            this.filesTarget.replaceChildren();
            await this.stream(this.sendUrlValue, body);
        }

        // POST, then show the reply's events as they arrive; reload the saved conversation at the end.
        async stream(url, body) {
            this.startAssistant();
            this.setBusy(true);
            this.controller = new AbortController();
            try {
                const response = await fetch(url, {
                    method: "POST",
                    body: body || new FormData(),
                    headers: { "X-CSRFToken": this.csrf() },
                    credentials: "same-origin",
                    signal: this.controller.signal,
                });
                if (!response.ok || !response.body) {
                    let message = this.strings.failed;
                    try {
                        message = (await response.json()).error || message;
                    } catch (error) {
                        /* not JSON */
                    }
                    this.appendError(message);
                } else {
                    await this.readEvents(response.body);
                }
            } catch (error) {
                this.appendError(error.name === "AbortError" ? this.strings.stopped : this.strings.failed);
            } finally {
                this.setBusy(false);
                await this.reload();
                this.inputTarget.focus();
            }
            await this.runQueued();
        }

        csrf() {
            return this.element.querySelector("[name=csrfmiddlewaretoken]").value;
        }

        // --- attachments ----------------------------------------------------------

        attach() {
            this.pickerTarget.click();
        }

        picked() {
            this.addFiles(this.pickerTarget.files);
            this.pickerTarget.value = "";
        }

        dragover(event) {
            if (!event.dataTransfer || ![...event.dataTransfer.types].includes("Files")) return;
            event.preventDefault();
            this.element.classList.add("wa-chat--dragging");
        }

        dragleave(event) {
            if (!this.element.contains(event.relatedTarget)) this.element.classList.remove("wa-chat--dragging");
        }

        drop(event) {
            if (!event.dataTransfer || !event.dataTransfer.files.length) return;
            event.preventDefault();
            this.element.classList.remove("wa-chat--dragging");
            this.addFiles(event.dataTransfer.files);
        }

        paste(event) {
            const files = event.clipboardData ? [...event.clipboardData.files] : [];
            if (files.length) {
                event.preventDefault();
                this.addFiles(files);
            }
        }

        addFiles(fileList) {
            const files = [...fileList];
            if (files.length > 10) this.appendError(this.strings.tooManyFiles);
            files.slice(0, 10).forEach((file) => this.upload(file));
        }

        async upload(file) {
            const item = { name: file.name, kind: file.type.startsWith("image/") ? "image" : "document" };
            item.preview = item.kind === "image" ? URL.createObjectURL(file) : "";
            this.attachments.push(item);
            item.chip = this.fileChip(item, true);
            this.filesTarget.appendChild(item.chip);
            const body = new FormData();
            body.append("files", file);
            try {
                const response = await fetch(this.uploadUrlValue, {
                    method: "POST",
                    body,
                    headers: { "X-CSRFToken": this.csrf() },
                    credentials: "same-origin",
                });
                const data = await response.json();
                if (data.uploads && data.uploads.length) {
                    Object.assign(item, data.uploads[0]);
                    item.chip.classList.remove("wa-file--loading");
                } else {
                    item.error = (data.errors && data.errors[0] && data.errors[0].error) || this.strings.failed;
                }
            } catch (error) {
                item.error = this.strings.failed;
            }
            if (item.error) {
                this.removeAttachment(item);
                this.appendError(item.error);
            }
        }

        removeAttachment(item) {
            this.attachments = this.attachments.filter((a) => a !== item);
            if (item.chip) item.chip.remove();
        }

        fileChip(file, removable = false) {
            const chip = this.make(removable ? "div" : "a", `wa-file${removable && !file.id ? " wa-file--loading" : ""}`);
            if (!removable && file.url) {
                chip.href = file.url;
                chip.target = "_blank";
                chip.rel = "noopener";
            }
            const src = file.preview || (file.kind === "image" ? file.url : "");
            if (src) {
                const image = document.createElement("img");
                image.src = src;
                image.alt = "";
                chip.appendChild(image);
            }
            const name = this.make("span", "");
            name.dir = "auto";
            name.textContent = file.name;
            chip.appendChild(name);
            if (removable) {
                const remove = this.make("button", "");
                remove.type = "button";
                remove.textContent = "×";
                remove.setAttribute("aria-label", `${this.strings.remove} ${file.name}`);
                remove.addEventListener("click", () => this.removeAttachment(file));
                chip.appendChild(remove);
            }
            return chip;
        }

        // --- cards and questions -------------------------------------------------

        // While a reply is still being written, a click on Confirm is remembered and shown,
        // and the card is confirmed as soon as the reply ends.
        async confirm(event) {
            const button = event.currentTarget;
            const card = button.closest(".wa-card");
            if (this.busy) {
                this.queued = { id: card.dataset.cardId, url: event.params.url };
                button.disabled = true;
                const status = card.querySelector(".wa-card__status");
                if (status) status.textContent = this.strings.confirmQueued;
                return;
            }
            button.disabled = true;
            await this.stream(event.params.url, this.cardBody(card));
        }

        // What a card sends when confirmed: the typed count of a delete, and answers to its questions.
        cardBody(card) {
            const body = new FormData();
            const typed = card.querySelector(".wa-card__typed");
            if (typed) body.append("typed", typed.value.trim());
            const answers = {};
            card.querySelectorAll(".wa-card__answer").forEach((input) => {
                if (input.value.trim()) answers[input.dataset.marker] = input.value.trim();
            });
            body.append("answers", JSON.stringify(answers));
            return body;
        }

        // After a reply: confirm the card that was clicked meanwhile, if it is still waiting.
        async runQueued() {
            const queued = this.queued;
            this.queued = null;
            if (!queued) return;
            const card = this.messagesTarget.querySelector(`[data-card-id="${queued.id}"]`);
            const button = card && card.querySelector("[data-action~='wagtail-agent-chat#confirm']");
            if (!button || button.disabled) {
                this.appendError(this.strings.confirmGone);
                return;
            }
            button.disabled = true;
            await this.stream(queued.url, this.cardBody(card));
        }

        // A delete card's button works only once the number of items is typed.
        typed(event) {
            const input = event.currentTarget;
            const button = input.parentElement.querySelector("[data-action~='wagtail-agent-chat#confirm']");
            if (button) button.disabled = input.value.trim() !== input.dataset.expected;
        }

        async cancel(event) {
            const button = event.currentTarget;
            const card = button.closest(".wa-card");
            if (this.queued && card && this.queued.id === card.dataset.cardId) this.queued = null;
            button.disabled = true;
            try {
                const response = await fetch(event.params.url, {
                    method: "POST",
                    headers: { "X-CSRFToken": this.csrf() },
                    credentials: "same-origin",
                });
                const data = await response.json();
                if (data.html) this.replaceCard(data.id, data.html);
            } catch (error) {
                button.disabled = false;
                this.appendError(this.strings.failed);
            }
            await this.reload();
        }

        choose(event) {
            if (this.busy) return;
            this.inputTarget.value = event.currentTarget.textContent.trim();
            this.direction();
            this.send(event);
        }

        // Load a card's preview only when it is opened.
        preview(event) {
            const details = event.currentTarget;
            const frame = details.querySelector("iframe");
            if (details.open && frame && !frame.src) frame.src = frame.dataset.src;
        }

        replaceCard(id, html) {
            const old = this.messagesTarget.querySelector(`[data-card-id="${id}"]`);
            const holder = document.createElement("div");
            holder.innerHTML = html;
            const card = holder.firstElementChild;
            if (old) old.replaceWith(card);
            else if (this.body) this.body.appendChild(card);
            return card;
        }

        stop() {
            if (this.controller) this.controller.abort();
        }

        async readEvents(stream) {
            const reader = stream.getReader();
            const decoder = new TextDecoder();
            let buffer = "";
            for (;;) {
                const { value, done } = await reader.read();
                if (done) break;
                buffer += decoder.decode(value, { stream: true });
                let end = buffer.indexOf("\n\n");
                while (end >= 0) {
                    const chunk = buffer.slice(0, end);
                    buffer = buffer.slice(end + 2);
                    chunk.split("\n").forEach((line) => {
                        if (!line.startsWith("data:")) return;
                        try {
                            this.handle(JSON.parse(line.slice(5).trim()));
                        } catch (error) {
                            /* an incomplete or unknown event: skip it */
                        }
                    });
                    end = buffer.indexOf("\n\n");
                }
            }
        }

        handle(event) {
            switch (event.type) {
                case "conversation":
                    this.setConversation(event);
                    break;
                case "title":
                    this.setTitle(event);
                    break;
                case "text":
                    this.appendText(event.text);
                    break;
                case "tool":
                    this.showTool(event);
                    break;
                case "card":
                    this.clearThinking();
                    this.currentText = null;
                    this.replaceCard(event.id, event.html);
                    this.scrollToEnd();
                    break;
                case "choices":
                    this.showChoices(event);
                    break;
                case "preview":
                    this.showPreview(event);
                    break;
                case "usage":
                    this.showUsage(event);
                    break;
                case "error":
                    this.appendError(event.message);
                    break;
                default:
                    break;
            }
        }

        // --- the conversation ------------------------------------------------------

        setConversation(event) {
            const isNew = String(event.id) !== this.conversationValue;
            this.conversationValue = String(event.id);
            this.messagesUrlValue = event.messages_url;
            if (isNew) {
                window.history.replaceState({}, "", event.url);
                const item = document.createElement("li");
                const link = document.createElement("a");
                link.href = event.url;
                link.dir = "auto";
                link.setAttribute("aria-current", "page");
                link.textContent = this.strings.untitled;
                link.dataset.conversation = String(event.id);
                item.appendChild(link);
                this.listTarget.querySelectorAll("[aria-current]").forEach((a) => a.removeAttribute("aria-current"));
                this.listTarget.prepend(item);
            }
        }

        setTitle(event) {
            const link =
                this.listTarget.querySelector(`[data-conversation="${event.id}"]`) ||
                this.listTarget.querySelector("[aria-current]");
            if (link && event.title) link.textContent = event.title;
            if (event.title) document.title = event.title;
        }

        async reload() {
            if (!this.messagesUrlValue) return;
            try {
                const response = await fetch(this.messagesUrlValue, { credentials: "same-origin" });
                if (!response.ok) return;
                // Keep what was typed into cards (answers, delete counts) across the reload.
                const typed = new Map();
                this.messagesTarget.querySelectorAll(".wa-card input").forEach((input) => {
                    const card = input.closest(".wa-card");
                    if (input.value) typed.set(`${card.dataset.cardId}|${input.dataset.marker || input.className}`, input.value);
                });
                this.messagesTarget.innerHTML = await response.text();
                this.messagesTarget.querySelectorAll(".wa-card input").forEach((input) => {
                    const card = input.closest(".wa-card");
                    const value = typed.get(`${card.dataset.cardId}|${input.dataset.marker || input.className}`);
                    if (value !== undefined) {
                        input.value = value;
                        input.dispatchEvent(new Event("input", { bubbles: true }));
                    }
                });
                this.renderMarkdown();
                this.scrollToEnd();
            } catch (error) {
                /* keep what was streamed */
            }
        }

        // --- building messages ---------------------------------------------------------

        appendUser(text, files = []) {
            const message = this.make("div", "wa-msg wa-msg--user");
            const holder = this.make("div", "");
            if (files.length) {
                const list = this.make("div", "wa-files");
                files.forEach((file) => list.appendChild(this.fileChip(file)));
                holder.appendChild(list);
            }
            const body = this.make("div", "wa-msg__body");
            body.dir = "auto";
            body.textContent = text;
            holder.appendChild(body);
            message.appendChild(holder);
            this.messagesTarget.appendChild(message);
            this.scrollToEnd();
        }

        startAssistant() {
            const message = this.make("div", "wa-msg wa-msg--assistant");
            this.body = this.make("div", "wa-msg__body");
            this.thinking = this.make("div", "wa-thinking");
            this.thinking.textContent = this.strings.thinking;
            this.body.appendChild(this.thinking);
            message.appendChild(this.body);
            this.messagesTarget.appendChild(message);
            this.currentText = null;
            this.tools = {};
            this.scrollToEnd();
        }

        clearThinking() {
            if (this.thinking) {
                this.thinking.remove();
                this.thinking = null;
            }
        }

        appendText(text) {
            this.clearThinking();
            if (!this.currentText) {
                this.currentText = this.make("div", "wa-md");
                this.currentText.dir = "auto";
                this.currentText.dataset.source = "";
                this.body.appendChild(this.currentText);
            }
            this.currentText.dataset.source += text;
            if (!this.pendingRender) {
                this.pendingRender = window.requestAnimationFrame(() => {
                    this.pendingRender = null;
                    if (this.currentText) this.currentText.innerHTML = md.render(this.currentText.dataset.source);
                    this.scrollToEnd();
                });
            }
        }

        showTool(event) {
            this.clearThinking();
            this.currentText = null;
            let chip = this.tools[event.id];
            if (!chip) {
                chip = this.make("div", "wa-tool");
                chip.innerHTML =
                    '<span class="wa-tool__icon" aria-hidden="true"></span><span class="wa-tool__label"></span><span class="wa-tool__summary" dir="auto"></span>';
                chip.querySelector(".wa-tool__label").textContent = event.label;
                this.tools[event.id] = chip;
                this.body.appendChild(chip);
            }
            chip.className = `wa-tool wa-tool--${event.status}`;
            chip.querySelector(".wa-tool__icon").textContent =
                event.status === "running" ? "…" : event.status === "done" ? "✓" : "!";
            chip.querySelector(".wa-tool__summary").textContent = event.summary || "";
            this.scrollToEnd();
        }

        showPreview(event) {
            if (!event.url) return;
            this.clearThinking();
            this.currentText = null;
            const box = this.make("details", "wa-card__preview wa-preview");
            box.open = true;
            const summary = this.make("summary", "");
            summary.dir = "auto";
            summary.textContent = `${this.strings.preview}: ${event.title}`;
            const frame = document.createElement("iframe");
            frame.title = this.strings.preview;
            frame.src = event.url;
            const open = this.make("p", "");
            const link = document.createElement("a");
            link.href = event.open_url || event.url;
            link.target = "_blank";
            link.rel = "noopener";
            link.textContent = this.strings.openPreview;
            open.appendChild(link);
            box.append(summary, frame, open);
            this.body.appendChild(box);
            this.scrollToEnd();
        }

        showChoices(event) {
            this.clearThinking();
            this.currentText = null;
            const box = this.make("div", "wa-choices");
            const question = this.make("p", "");
            question.dir = "auto";
            question.textContent = event.question;
            box.appendChild(question);
            event.options.forEach((option) => {
                const button = this.make("button", "button button-small button-secondary");
                button.type = "button";
                button.dir = "auto";
                button.textContent = option;
                button.dataset.action = "wagtail-agent-chat#choose";
                box.appendChild(button);
            });
            this.body.appendChild(box);
            this.scrollToEnd();
        }

        appendError(message) {
            this.clearThinking();
            const box = this.make("div", "wa-error");
            box.setAttribute("role", "alert");
            box.textContent = message;
            (this.body || this.messagesTarget).appendChild(box);
            this.currentText = null;
            this.scrollToEnd();
        }

        showUsage(event) {
            const today = Number(event.today).toLocaleString();
            const text = event.budget
                ? this.strings.tokensOf
                      .replace("%(today)s", today)
                      .replace("%(budget)s", Number(event.budget).toLocaleString())
                : this.strings.tokens.replace("%(today)s", today);
            this.usageTarget.textContent = text;
        }

        setBusy(busy) {
            this.busy = busy;
            this.submitTarget.textContent = busy ? this.strings.stop : this.strings.send;
            this.submitTarget.classList.toggle("button-secondary", busy);
            this.element.classList.toggle("wa-chat--busy", busy);
            if (!busy) this.clearThinking();
        }

        make(tag, className) {
            const element = document.createElement(tag);
            element.className = className;
            return element;
        }
    }

    window.wagtail.app.register("wagtail-agent-chat", AgentChat);
})();
