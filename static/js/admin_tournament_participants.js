"use strict";

document.addEventListener("DOMContentLoaded", () => {
    const payloadNode = document.getElementById("tournament-outreach-payload");
    let config = {
        tournament_id: null,
        records: {},
        statuses: [
            { value: "", label: "Без статуса", bucket: "available" },
            { value: "participating", label: "Участвует", bucket: "selected" },
            { value: "thinking", label: "Думает", bucket: "possible" },
            { value: "callback", label: "Перезвонить", bucket: "possible" },
            { value: "promised", label: "Обещал сыграть", bucket: "possible" },
            { value: "no_answer", label: "Не дозвонился", bucket: "available" },
            { value: "declined", label: "Отказался", bucket: "declined" },
            { value: "wrong_dates", label: "Не подходят даты", bucket: "declined" },
            { value: "busy_injury", label: "Занят / травма", bucket: "declined" },
        ],
        call_url: "",
        update_url: "",
        crm_url_template: "",
    };
    if (payloadNode && payloadNode.textContent) {
        try {
            const parsed = JSON.parse(payloadNode.textContent);
            if (parsed && typeof parsed === "object") {
                config = Object.assign(config, parsed);
            }
        } catch (_err) {
            // Используем конфигурацию по умолчанию.
        }
    }

    const statusBucketMap = new Map();
    const statusLabelMap = new Map();
    for (const item of config.statuses || []) {
        statusBucketMap.set(item.value, item.bucket);
        statusLabelMap.set(item.value, item.label);
    }

    const getCsrfToken = () => {
        const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (input && input.value) return input.value;
        const match = document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/);
        return match ? decodeURIComponent(match[1]) : "";
    };

    const formatDateRu = (dateObj) => {
        const dd = String(dateObj.getDate()).padStart(2, "0");
        const mm = String(dateObj.getMonth() + 1).padStart(2, "0");
        const yyyy = dateObj.getFullYear();
        return `${dd}.${mm}.${yyyy}`;
    };

    const formatDateTimeRu = (dateObj) => {
        const hh = String(dateObj.getHours()).padStart(2, "0");
        const min = String(dateObj.getMinutes()).padStart(2, "0");
        return `${formatDateRu(dateObj)} ${hh}:${min}`;
    };

    const isoDateOffset = (daysOffset) => {
        const dt = new Date();
        dt.setDate(dt.getDate() + daysOffset);
        const yyyy = dt.getFullYear();
        const mm = String(dt.getMonth() + 1).padStart(2, "0");
        const dd = String(dt.getDate()).padStart(2, "0");
        return `${yyyy}-${mm}-${dd}`;
    };

    const formatIsoToRu = (isoStr) => {
        if (!isoStr || typeof isoStr !== "string") return "";
        const parts = isoStr.split("-");
        if (parts.length !== 3) return isoStr;
        return `${parts[2]}.${parts[1]}.${parts[0]}`;
    };

    const el = (tag, text = "", className = "") => {
        const node = document.createElement(tag);
        if (text) node.textContent = text;
        if (className) node.className = className;
        return node;
    };

    const btn = (text, action, className = "") => {
        const node = el("button", text, className);
        node.type = "button";
        node.addEventListener("click", action);
        return node;
    };

    const PANES = [
        {
            key: "available",
            title: "Доступные игроки",
            subtitle: "Ещё не приглашены или не дозвонились",
            accentClass: "tpp-pane--available",
            bulkAction: "add",
        },
        {
            key: "possible",
            title: "Возможные участники",
            subtitle: "Думают, ждут перезвона или обещали сыграть",
            accentClass: "tpp-pane--possible",
            bulkAction: "add",
        },
        {
            key: "selected",
            title: "Выбранные участники",
            subtitle: "Записаны в состав этого турнира",
            accentClass: "tpp-pane--selected",
            bulkAction: "remove",
        },
        {
            key: "declined",
            title: "Отказались",
            subtitle: "Отказались, не подходят даты или заняты",
            accentClass: "tpp-pane--declined",
            bulkAction: null,
        },
    ];

    for (const select of document.querySelectorAll("select[data-player-picker]")) {
        const picker = el("div", "", "tournament-player-picker tpp-grid");
        select.after(picker);
        select.hidden = true;

        // Скрытое поле для сохранения CRM-действий при создании нового турнира.
        const pendingInput = el("input");
        pendingInput.type = "hidden";
        pendingInput.name = "outreach_pending_payload";
        pendingInput.value = "";
        picker.before(pendingInput);

        const stateByPlayer = new Map();
        for (const [playerId, rec] of Object.entries(config.records || {})) {
            stateByPlayer.set(String(playerId), Object.assign({}, rec));
        }

        const pendingByPlayer = new Map();
        const revealed = new Set();
        const openNotes = new Set();
        const draftNotes = new Map();
        const feedbackTimers = new Map();
        const feedbackByPlayer = new Map();

        const syncPendingInput = () => {
            if (config.tournament_id) return;
            const obj = {};
            for (const [pid, rec] of pendingByPlayer.entries()) {
                obj[pid] = rec;
            }
            pendingInput.value = Object.keys(obj).length ? JSON.stringify(obj) : "";
        };

        const getRecord = (playerId) => {
            const key = String(playerId);
            if (!stateByPlayer.has(key)) {
                return {
                    player_id: Number(playerId),
                    status: "",
                    status_label: "",
                    bucket: "available",
                    callback_date: "",
                    callback_date_label: "",
                    note: "",
                    last_called_at: "",
                    last_called_label: "",
                    last_called_full: "",
                };
            }
            return stateByPlayer.get(key);
        };

        const setFeedback = (playerId, text, tone = "ok") => {
            const key = String(playerId);
            feedbackByPlayer.set(key, { text, tone });
            if (feedbackTimers.has(key)) {
                clearTimeout(feedbackTimers.get(key));
            }
            feedbackTimers.set(
                key,
                setTimeout(() => {
                    feedbackByPlayer.delete(key);
                    feedbackTimers.delete(key);
                    renderAll();
                }, 2400)
            );
        };

        const getPlayerBucket = (option) => {
            if (option.selected) return "selected";
            const rec = getRecord(option.value);
            const bucket = statusBucketMap.get(rec.status || "") || "available";
            return bucket === "selected" ? "available" : bucket;
        };

        const setLocalParticipating = (playerId, isParticipating) => {
            const key = String(playerId);
            const current = getRecord(key);
            if (isParticipating) {
                const updated = Object.assign({}, current, {
                    status: "participating",
                    status_label: statusLabelMap.get("participating") || "Участвует",
                    bucket: "selected",
                    callback_date: "",
                    callback_date_label: "",
                });
                stateByPlayer.set(key, updated);
                if (!config.tournament_id) {
                    pendingByPlayer.set(
                        key,
                        Object.assign({}, pendingByPlayer.get(key) || {}, updated)
                    );
                    syncPendingInput();
                }
            } else if (current.status === "participating") {
                const updated = Object.assign({}, current, {
                    status: "",
                    status_label: "",
                    bucket: "available",
                });
                stateByPlayer.set(key, updated);
                if (!config.tournament_id && pendingByPlayer.has(key)) {
                    pendingByPlayer.set(
                        key,
                        Object.assign({}, pendingByPlayer.get(key), updated)
                    );
                    syncPendingInput();
                }
            }
        };

        const postJson = async (url, body) => {
            const resp = await fetch(url, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": getCsrfToken(),
                    "X-Requested-With": "XMLHttpRequest",
                },
                body: JSON.stringify(body),
                credentials: "same-origin",
            });
            const data = await resp.json().catch(() => ({ ok: false, error: "Ошибка ответа сервера" }));
            if (!resp.ok || !data.ok) {
                throw new Error(data.error || "Не удалось сохранить изменения");
            }
            return data.record;
        };

        const recordCall = async (playerId) => {
            const key = String(playerId);
            const now = new Date();
            const optimistic = Object.assign({}, getRecord(key), {
                last_called_at: now.toISOString(),
                last_called_label: formatDateRu(now),
                last_called_full: formatDateTimeRu(now),
            });
            stateByPlayer.set(key, optimistic);
            setFeedback(key, "Звонок отмечен", "ok");

            if (!config.tournament_id || !config.call_url) {
                pendingByPlayer.set(key, Object.assign({}, pendingByPlayer.get(key) || {}, optimistic));
                syncPendingInput();
                renderAll();
                return;
            }
            renderAll();
            try {
                const saved = await postJson(config.call_url, { player_id: Number(playerId) });
                stateByPlayer.set(key, saved);
                setFeedback(key, "Звонок сохранён", "ok");
            } catch (err) {
                setFeedback(key, err.message || "Ошибка сохранения звонка", "err");
            }
            renderAll();
        };

        const saveOutreach = async (playerId, patch) => {
            const key = String(playerId);
            const current = getRecord(key);
            const nextStatus = patch.status !== undefined ? patch.status : current.status;
            const nextCallback =
                patch.callback_date !== undefined
                    ? patch.callback_date
                    : nextStatus === "callback"
                    ? current.callback_date
                    : "";
            const nextNote = patch.note !== undefined ? patch.note : current.note;

            const optimistic = Object.assign({}, current, {
                status: nextStatus,
                status_label: statusLabelMap.get(nextStatus) || "",
                bucket: statusBucketMap.get(nextStatus) || "available",
                callback_date: nextStatus === "callback" ? nextCallback : "",
                callback_date_label:
                    nextStatus === "callback" && nextCallback ? formatIsoToRu(nextCallback) : "",
                note: nextNote,
            });
            stateByPlayer.set(key, optimistic);

            if (!config.tournament_id || !config.update_url) {
                pendingByPlayer.set(key, Object.assign({}, pendingByPlayer.get(key) || {}, optimistic));
                syncPendingInput();
                setFeedback(key, "Сохранится с турниром", "ok");
                renderAll();
                return;
            }

            setFeedback(key, "Сохранение…", "pending");
            renderAll();
            try {
                const saved = await postJson(
                    config.update_url,
                    Object.assign({ player_id: Number(playerId) }, patch)
                );
                stateByPlayer.set(key, saved);
                setFeedback(key, "Сохранено ✓", "ok");
            } catch (err) {
                setFeedback(key, err.message || "Ошибка сохранения", "err");
            }
            renderAll();
        };

        const mobile = window.matchMedia("(max-width: 767px)");
        const pageSize = 8;
        const paneRenderers = [];
        const cityUpdaters = [];

        const renderAll = () => {
            paneRenderers.forEach((fn) => fn());
        };
        const refreshAll = () => {
            cityUpdaters.forEach((fn) => fn());
            renderAll();
        };

        const cityName = (option) => option.dataset.city || "Город не указан";

        const crmUrlFor = (playerId) => {
            if (!config.crm_url_template) return "";
            return config.crm_url_template.replace("/0/", `/${playerId}/`);
        };

        for (const paneCfg of PANES) {
            const pane = el("section", "", `tpp-pane ${paneCfg.accentClass}`);

            const header = el("header", "", "tpp-pane-header");
            const titleWrap = el("div", "", "tpp-pane-title-wrap");
            const titleRow = el("div", "", "tpp-pane-title-row");
            const title = el("h3", paneCfg.title);
            const totalBadge = el("span", "0", "tpp-count-badge");
            titleRow.append(title, totalBadge);
            const subtitle = el("p", paneCfg.subtitle, "tpp-pane-subtitle");
            titleWrap.append(titleRow, subtitle);
            header.append(titleWrap);

            const search = el("input");
            search.type = "search";
            search.placeholder = "Имя, фамилия или заметка";
            search.setAttribute("aria-label", `${paneCfg.title} — поиск`);

            const city = el("input");
            city.type = "search";
            city.placeholder = "Поиск города";
            const suggestions = el("datalist");
            suggestions.id = `${select.id}-cities-${paneCfg.key}`;
            city.setAttribute("list", suggestions.id);
            city.setAttribute("aria-label", `${paneCfg.title} — город`);

            const filters = el("div", "", "participant-filters");
            filters.append(search, city, suggestions);

            const count = el("span", "", "tpp-found-summary");
            count.setAttribute("role", "status");
            count.setAttribute("aria-atomic", "true");

            const actions = el("div", "", "participant-actions");
            actions.append(count);

            let visible = [];
            let limit = pageSize;

            const moveOptions = (options, toSelected) => {
                for (const opt of options) {
                    opt.selected = toSelected;
                    setLocalParticipating(opt.value, toSelected);
                }
                select.dispatchEvent(new Event("change", { bubbles: true }));
            };

            let bulkBtn = null;
            if (paneCfg.bulkAction === "add") {
                bulkBtn = btn("", () => moveOptions(visible, true), "tpp-btn tpp-btn--ghost");
                actions.append(bulkBtn);
            } else if (paneCfg.bulkAction === "remove") {
                bulkBtn = btn("", () => moveOptions(visible, false), "tpp-btn tpp-btn--ghost");
                actions.append(bulkBtn);
            }

            const list = el("ul", "", "tpp-list");
            const moreBtn = btn(
                "",
                () => {
                    limit += pageSize;
                    renderPane();
                },
                "tpp-btn tpp-btn--more"
            );

            pane.append(header, filters, actions, list, moreBtn);
            picker.append(pane);

            function renderPane() {
                const prevScroll = list.scrollTop;
                const options = Array.from(select.options);
                const bucketOptions = options.filter((o) => getPlayerBucket(o) === paneCfg.key);
                totalBadge.textContent = String(bucketOptions.length);

                const cityQuery = city.value.trim().toLowerCase();
                const exactCity = Array.from(suggestions.options).some(
                    (o) => o.value.toLowerCase() === cityQuery
                );
                const queryText = search.value.trim().toLowerCase();
                const words = queryText ? queryText.split(/\s+/) : [];

                visible = bucketOptions.filter((o) => {
                    const cName = cityName(o).toLowerCase();
                    const cityMatch = exactCity ? cName === cityQuery : cName.includes(cityQuery);
                    if (!cityMatch) return false;
                    if (!words.length) return true;
                    const rec = getRecord(o.value);
                    const haystack = `${o.text} ${rec.note || ""} ${rec.status_label || ""}`.toLowerCase();
                    return words.every((w) => haystack.includes(w));
                });

                const shown = mobile.matches ? visible.slice(0, limit) : visible;
                const remaining = visible.length - shown.length;
                moreBtn.hidden = remaining === 0;
                moreBtn.textContent = `Показать ещё ${Math.min(remaining, pageSize)}`;

                const summary = remaining
                    ? `Показано ${shown.length} из ${visible.length}`
                    : `Найдено игроков: ${visible.length}`;
                if (count.textContent !== summary) count.textContent = summary;

                if (bulkBtn) {
                    bulkBtn.textContent =
                        (paneCfg.bulkAction === "remove" ? "Убрать всех" : "Добавить всех") +
                        ` (${visible.length})`;
                    bulkBtn.disabled = !visible.length;
                }

                list.replaceChildren();

                for (const option of shown) {
                    const pid = String(option.value);
                    const rec = getRecord(pid);
                    const row = el("li", "", "tpp-card");

                    // Строка 1: имя, город, ссылка CRM, телефон, кнопка Добавить/Убрать
                    const topRow = el("div", "", "tpp-card-top");

                    const identity = el("div", "", "tpp-identity");
                    const nameSpan = el("span", option.text, "tpp-player-name");
                    identity.append(nameSpan);
                    if (option.dataset.city) {
                        identity.append(el("span", option.dataset.city, "tpp-player-city"));
                    }
                    const crmHref = crmUrlFor(pid);
                    if (crmHref) {
                        const crmLink = el("a", "CRM", "tpp-crm-link");
                        crmLink.href = crmHref;
                        crmLink.target = "_blank";
                        crmLink.rel = "noopener";
                        crmLink.title = "Открыть полную историю клиента в CRM";
                        identity.append(crmLink);
                    }

                    const topActions = el("div", "", "tpp-top-actions");

                    // Телефон и звонок
                    const contact = el("span", "", "tpp-contact");
                    const renderRevealedPhone = () => {
                        revealed.add(pid);
                        const phoneSpan = el("span", option.dataset.phone, "tpp-phone-number");
                        const callLink = el("a", "Позвонить", "tpp-btn tpp-btn--call");
                        callLink.href = option.dataset.tel;
                        callLink.addEventListener("click", () => {
                            recordCall(pid);
                        });
                        contact.replaceChildren(phoneSpan, callLink);
                    };

                    if (!option.dataset.tel) {
                        contact.append(el("span", "Нет телефона", "tpp-muted"));
                    } else if (revealed.has(pid)) {
                        renderRevealedPhone();
                    } else {
                        contact.append(
                            btn("Показать телефон", renderRevealedPhone, "tpp-btn tpp-btn--subtle")
                        );
                    }

                    const moveBtn = btn(
                        option.selected ? "Убрать" : "Добавить",
                        () => moveOptions([option], !option.selected),
                        option.selected
                            ? "tpp-btn tpp-btn--remove"
                            : "tpp-btn tpp-btn--add"
                    );

                    topActions.append(contact, moveBtn);
                    topRow.append(identity, topActions);

                    // Строка 2: бейдж звонка, статус, дата перезвона, кнопка заметки
                    const controls = el("div", "", "tpp-controls");

                    if (rec.last_called_label) {
                        const callBadge = el(
                            "span",
                            `Звонил ${rec.last_called_label}`,
                            "tpp-badge tpp-badge--called"
                        );
                        if (rec.last_called_full) {
                            callBadge.title = `Последний звонок: ${rec.last_called_full}`;
                        }
                        controls.append(callBadge);
                    } else {
                        const markCallBtn = btn(
                            "Отметить звонок",
                            () => recordCall(pid),
                            "tpp-btn tpp-btn--micro"
                        );
                        markCallBtn.title = "Зафиксировать звонок вручную";
                        controls.append(markCallBtn);
                    }

                    const statusSelect = el("select", "", "tpp-status-select");
                    statusSelect.setAttribute("aria-label", `Статус для ${option.text}`);
                    for (const st of config.statuses || []) {
                        const optNode = new Option(st.label, st.value);
                        if (st.value === (rec.status || "")) optNode.selected = true;
                        statusSelect.append(optNode);
                    }
                    if (rec.status) {
                        statusSelect.dataset.status = rec.status;
                    }
                    statusSelect.addEventListener("change", () => {
                        const newStatus = statusSelect.value;
                        if (newStatus === "participating") {
                            moveOptions([option], true);
                            return;
                        }
                        const patch = { status: newStatus };
                        if (newStatus === "callback" && !rec.callback_date) {
                            patch.callback_date = isoDateOffset(1);
                        }
                        saveOutreach(pid, patch);
                    });
                    controls.append(statusSelect);

                    if (rec.status === "callback") {
                        const cbWrap = el("div", "", "tpp-callback-wrap");
                        const dateInput = el("input", "", "tpp-date-input");
                        dateInput.type = "date";
                        dateInput.value = rec.callback_date || "";
                        dateInput.setAttribute("aria-label", `Дата перезвона для ${option.text}`);
                        dateInput.addEventListener("change", () => {
                            saveOutreach(pid, {
                                status: "callback",
                                callback_date: dateInput.value,
                            });
                        });
                        const tomorrowChip = btn(
                            "Завтра",
                            () =>
                                saveOutreach(pid, {
                                    status: "callback",
                                    callback_date: isoDateOffset(1),
                                }),
                            "tpp-chip"
                        );
                        const plus3Chip = btn(
                            "+3 дн",
                            () =>
                                saveOutreach(pid, {
                                    status: "callback",
                                    callback_date: isoDateOffset(3),
                                }),
                            "tpp-chip"
                        );
                        cbWrap.append(dateInput, tomorrowChip, plus3Chip);
                        controls.append(cbWrap);
                    }

                    const hasNote = Boolean((rec.note || "").trim());
                    const noteToggle = btn(
                        hasNote ? "Заметка •" : "Заметка",
                        () => {
                            if (openNotes.has(pid)) {
                                openNotes.delete(pid);
                            } else {
                                openNotes.add(pid);
                                if (!draftNotes.has(pid)) {
                                    draftNotes.set(pid, rec.note || "");
                                }
                            }
                            renderPane();
                        },
                        `tpp-btn tpp-btn--note${hasNote ? " has-note" : ""}${
                            openNotes.has(pid) ? " is-open" : ""
                        }`
                    );
                    controls.append(noteToggle);

                    const fb = feedbackByPlayer.get(pid);
                    if (fb) {
                        controls.append(
                            el("span", fb.text, `tpp-feedback tpp-feedback--${fb.tone}`)
                        );
                    }

                    row.append(topRow, controls);

                    // Превью заметки (когда редактор свернут, но заметка есть)
                    if (hasNote && !openNotes.has(pid)) {
                        const preview = el("div", rec.note, "tpp-note-preview");
                        preview.title = "Нажмите, чтобы редактировать заметку";
                        preview.addEventListener("click", () => {
                            openNotes.add(pid);
                            draftNotes.set(pid, rec.note || "");
                            renderPane();
                        });
                        row.append(preview);
                    }

                    // Инлайн-редактор заметки
                    if (openNotes.has(pid)) {
                        const editor = el("div", "", "tpp-note-editor");
                        const textarea = el("textarea", "", "tpp-note-textarea");
                        textarea.rows = 2;
                        textarea.placeholder =
                            "Например: сказал, что не сможет в эти даты, но готов сыграть в следующем месяце…";
                        textarea.value = draftNotes.has(pid) ? draftNotes.get(pid) : rec.note || "";
                        textarea.addEventListener("input", () => {
                            draftNotes.set(pid, textarea.value);
                        });
                        textarea.addEventListener("keydown", (ev) => {
                            if ((ev.ctrlKey || ev.metaKey) && ev.key === "Enter") {
                                ev.preventDefault();
                                const val = textarea.value;
                                draftNotes.delete(pid);
                                openNotes.delete(pid);
                                saveOutreach(pid, { note: val });
                            }
                        });

                        const editorActions = el("div", "", "tpp-note-actions");
                        const saveBtn = btn(
                            "Сохранить заметку",
                            () => {
                                const val = textarea.value;
                                draftNotes.delete(pid);
                                openNotes.delete(pid);
                                saveOutreach(pid, { note: val });
                            },
                            "tpp-btn tpp-btn--primary"
                        );
                        const cancelBtn = btn(
                            "Свернуть",
                            () => {
                                draftNotes.delete(pid);
                                openNotes.delete(pid);
                                renderPane();
                            },
                            "tpp-btn tpp-btn--subtle"
                        );
                        editorActions.append(saveBtn, cancelBtn);
                        editor.append(textarea, editorActions);
                        row.append(editor);
                    }

                    list.append(row);
                }

                if (!visible.length) {
                    const emptyText =
                        search.value || cityQuery
                            ? "По фильтру игроки не найдены"
                            : "Пока пусто";
                    list.append(el("li", emptyText, "tpp-empty"));
                }

                list.scrollTop = prevScroll;
            }

            function updateCities() {
                const names = [...new Set(Array.from(select.options, cityName))];
                names.sort((a, b) => a.localeCompare(b, "ru"));
                suggestions.replaceChildren(...names.map((name) => new Option(name, name)));
            }

            paneRenderers.push(renderPane);
            cityUpdaters.push(updateCities);

            const resetPage = () => {
                limit = pageSize;
                renderPane();
            };
            search.addEventListener("input", resetPage);
            city.addEventListener("input", resetPage);
            mobile.addEventListener("change", resetPage);
        }

        select.addEventListener("change", renderAll);
        new MutationObserver(refreshAll).observe(select, { childList: true, subtree: true });
        refreshAll();
    }

    // Контроль несохранённых изменений в карточке турнира
    const primaryPicker = document.querySelector("select[data-player-picker]");
    const tournamentForm = primaryPicker ? primaryPicker.closest("form") : null;
    if (tournamentForm) {
        let formDirty = false;
        let isSubmitting = false;
        let pendingHref = "";
        let lastFocused = null;

        const hasUnsavedDraftNote = () =>
            Boolean(tournamentForm.querySelector(".tpp-note-editor"));

        const hasPendingOutreach = () => {
            const pending = tournamentForm.querySelector(
                'input[name="outreach_pending_payload"]'
            );
            return Boolean(pending && pending.value);
        };

        const isDirty = () => formDirty || hasUnsavedDraftNote() || hasPendingOutreach();

        const isIgnoredControl = (target) => {
            if (!target || !(target instanceof HTMLElement)) return true;
            if (target.closest(".participant-filters")) return true;
            if (target.closest(".tpp-controls")) return true;
            if (target.classList.contains("tpp-note-textarea")) return true;
            if (target.name === "_unsaved_redirect_to") return true;
            return false;
        };

        const markDirtyOnEvent = (ev) => {
            const target = ev.target;
            if (isIgnoredControl(target)) return;
            if (
                ev.isTrusted ||
                (target instanceof HTMLElement &&
                    target.matches("select[data-player-picker]"))
            ) {
                formDirty = true;
            }
        };

        tournamentForm.addEventListener("input", markDirtyOnEvent, true);
        tournamentForm.addEventListener("change", markDirtyOnEvent, true);

        // Валидная отправка формы (через кнопки Django Admin или модалку) снимает блокировку
        tournamentForm.addEventListener("submit", () => {
            isSubmitting = true;
        });

        // Скрытое поле для безопасного редиректа после «Сохранить и перейти»
        let redirectInput = tournamentForm.querySelector(
            'input[name="_unsaved_redirect_to"]'
        );
        if (!redirectInput) {
            redirectInput = el("input");
            redirectInput.type = "hidden";
            redirectInput.name = "_unsaved_redirect_to";
            redirectInput.value = "";
            tournamentForm.append(redirectInput);
        }

        // Если нажата обычная кнопка «Сохранить» — очищаем кастомный редирект
        for (const submitBtn of tournamentForm.querySelectorAll(
            'input[type="submit"], button[type="submit"]'
        )) {
            submitBtn.addEventListener("click", () => {
                redirectInput.value = "";
            });
        }

        // Модальное окно подтверждения выхода
        const backdrop = el("div", "", "tpp-modal-backdrop");
        backdrop.hidden = true;
        backdrop.setAttribute("role", "dialog");
        backdrop.setAttribute("aria-modal", "true");
        backdrop.setAttribute("aria-labelledby", "tpp-unsaved-title");

        const dialog = el("div", "", "tpp-modal-dialog");
        const modalTitle = el("h3", "Несохранённые изменения", "tpp-modal-title");
        modalTitle.id = "tpp-unsaved-title";
        const modalText = el(
            "p",
            "В карточке турнира есть несохранённые изменения. Если выйти без сохранения, они будут потеряны, а добавленным игрокам не отправятся уведомления.",
            "tpp-modal-text"
        );

        const modalActions = el("div", "", "tpp-modal-actions");

        const closeModal = () => {
            backdrop.classList.remove("is-open");
            backdrop.hidden = true;
            pendingHref = "";
            if (lastFocused && typeof lastFocused.focus === "function") {
                lastFocused.focus();
            }
            lastFocused = null;
        };

        const saveAndLeaveBtn = btn(
            "Сохранить и перейти",
            () => {
                const targetUrl = pendingHref;
                closeModal();
                redirectInput.value = targetUrl;
                if (typeof tournamentForm.requestSubmit === "function") {
                    tournamentForm.requestSubmit();
                } else {
                    isSubmitting = true;
                    tournamentForm.submit();
                }
            },
            "tpp-modal-btn tpp-modal-btn--primary"
        );

        const leaveWithoutSavingBtn = btn(
            "Выйти без сохранения",
            () => {
                const targetUrl = pendingHref;
                isSubmitting = true;
                closeModal();
                if (targetUrl) {
                    window.location.assign(targetUrl);
                }
            },
            "tpp-modal-btn tpp-modal-btn--danger"
        );

        const stayBtn = btn(
            "Вернуться к редактированию",
            closeModal,
            "tpp-modal-btn tpp-modal-btn--secondary"
        );

        modalActions.append(saveAndLeaveBtn, leaveWithoutSavingBtn, stayBtn);
        dialog.append(modalTitle, modalText, modalActions);
        backdrop.append(dialog);
        document.body.append(backdrop);

        const openModal = (href) => {
            pendingHref = href;
            lastFocused = document.activeElement;
            backdrop.hidden = false;
            requestAnimationFrame(() => {
                backdrop.classList.add("is-open");
                saveAndLeaveBtn.focus();
            });
        };

        backdrop.addEventListener("click", (ev) => {
            if (ev.target === backdrop) closeModal();
        });

        document.addEventListener("keydown", (ev) => {
            if (ev.key === "Escape" && !backdrop.hidden) {
                ev.preventDefault();
                closeModal();
            }
        });

        // Перехват кликов по ссылкам навигации (другие разделы админки, выход на сайт и т.д.)
        document.addEventListener(
            "click",
            (ev) => {
                if (isSubmitting || !isDirty()) return;
                if (ev.defaultPrevented) return;
                if (ev.button !== 0 || ev.metaKey || ev.ctrlKey || ev.shiftKey || ev.altKey) {
                    return;
                }
                const link = ev.target instanceof Element ? ev.target.closest("a[href]") : null;
                if (!link) return;
                if (link.closest(".tournament-player-picker") || link.closest(".tpp-modal-backdrop")) {
                    return;
                }
                if (link.target && link.target.toLowerCase() === "_blank") return;
                if (link.hasAttribute("download")) return;

                const rawHref = (link.getAttribute("href") || "").trim();
                if (
                    !rawHref ||
                    rawHref.startsWith("#") ||
                    rawHref.startsWith("javascript:") ||
                    rawHref.startsWith("tel:") ||
                    rawHref.startsWith("mailto:")
                ) {
                    return;
                }

                ev.preventDefault();
                openModal(link.href);
            },
            true
        );

        // Защита от закрытия вкладки / обновления страницы / кнопки «Назад»
        window.addEventListener("beforeunload", (ev) => {
            if (isSubmitting || !isDirty()) return;
            ev.preventDefault();
            ev.returnValue = "";
        });
    }
});
