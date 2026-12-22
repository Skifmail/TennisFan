/**
 * Защита от потери несохранённых изменений в единой карточке игрока (#player_form).
 * При попытке перейти по ссылке с несохранёнными правками открывает диалог
 * с выбором «Сохранить и перейти», «Выйти без сохранения» или «Остаться в карточке».
 * При закрытии/перезагрузке вкладки включает системное предупреждение браузера.
 */
(function () {
    "use strict";

    function createEl(tag, text, className) {
        var node = document.createElement(tag);
        if (className) node.className = className;
        if (text) node.textContent = text;
        return node;
    }

    /**
     * Собрать канонический слепок значений всех значимых полей формы игрока,
     * включая виджеты FilteredSelectMultiple (groups / user_permissions) и инлайны.
     * @param {HTMLFormElement} form
     * @returns {string}
     */
    function serializeFormState(form) {
        var entries = [];
        var elements = form.querySelectorAll("input, select, textarea");

        for (var i = 0; i < elements.length; i++) {
            var el = elements[i];
            if (!el.name || el.disabled) continue;

            if (
                el.name === "csrfmiddlewaretoken" ||
                el.name === "_unsaved_redirect_to" ||
                el.name.slice(-4) === "_old"
            ) {
                continue;
            }

            var type = (el.type || "").toLowerCase();
            if (
                type === "submit" ||
                type === "button" ||
                type === "reset" ||
                type === "image"
            ) {
                continue;
            }

            // Игнорируем шаблонную строку инлайна и поисковые фильтры виджета прав
            if (
                el.closest(".empty-form") ||
                el.closest(".selector-filter") ||
                el.closest(".selector-available")
            ) {
                continue;
            }

            if (type === "checkbox" || type === "radio") {
                entries.push(el.name + "=" + (el.checked ? "1" : "0") + ":" + el.value);
                continue;
            }

            if (type === "file") {
                var fileSig = "";
                if (el.files && el.files.length > 0) {
                    var names = [];
                    for (var fIdx = 0; fIdx < el.files.length; fIdx++) {
                        names.push(el.files[fIdx].name + ":" + el.files[fIdx].size);
                    }
                    fileSig = names.join(",");
                } else {
                    fileSig = el.value || "";
                }
                entries.push(el.name + "=" + fileSig);
                continue;
            }

            if (el.tagName === "SELECT" && el.multiple) {
                var chosenValues = [];
                if (
                    window.SelectBox &&
                    window.SelectBox.cache &&
                    Array.isArray(window.SelectBox.cache[el.id])
                ) {
                    var cached = window.SelectBox.cache[el.id];
                    for (var cIdx = 0; cIdx < cached.length; cIdx++) {
                        chosenValues.push(String(cached[cIdx].value));
                    }
                } else if (el.id.slice(-3) === "_to" || el.closest(".selector-chosen")) {
                    for (var oIdx = 0; oIdx < el.options.length; oIdx++) {
                        chosenValues.push(String(el.options[oIdx].value));
                    }
                } else {
                    for (var sIdx = 0; sIdx < el.options.length; sIdx++) {
                        if (el.options[sIdx].selected) {
                            chosenValues.push(String(el.options[sIdx].value));
                        }
                    }
                }
                chosenValues.sort();
                entries.push(el.name + "=[" + chosenValues.join(",") + "]");
                continue;
            }

            entries.push(el.name + "=" + (el.value || ""));
        }

        entries.sort();
        return entries.join("\n");
    }

    function initUnsavedGuard() {
        var playerForm = document.getElementById("player_form");
        if (!playerForm) return;

        var isAddForm = Boolean(document.querySelector(".upa-add-banner"));
        var hasServerErrors = Boolean(
            playerForm.querySelector(".errornote, .errorlist, .upa-field--error")
        );

        var initialSnapshot = serializeFormState(playerForm);
        var userInteracted = false;
        var isSubmitting = false;
        var pendingHref = "";
        var lastFocused = null;

        // Если SelectFilter2 или inlines завершат инициализацию на window.load до ввода пользователя,
        // обновим эталонный слепок, чтобы исключить ложные срабатывания.
        window.addEventListener("load", function () {
            if (!userInteracted && !hasServerErrors) {
                initialSnapshot = serializeFormState(playerForm);
            }
        });

        function markInteracted(ev) {
            var target = ev.target;
            if (!target || !(target instanceof HTMLElement)) return;
            if (target.closest(".selector-filter")) return;
            if (target.name === "_unsaved_redirect_to") return;
            userInteracted = true;
        }

        playerForm.addEventListener("input", markInteracted, true);
        playerForm.addEventListener("change", markInteracted, true);

        function isDirty() {
            if (hasServerErrors) return true;
            return serializeFormState(playerForm) !== initialSnapshot;
        }

        // Раскрываем свёрнутый <details>, если вдруг браузер подсветит внутри него невалидное поле
        playerForm.addEventListener(
            "invalid",
            function (ev) {
                var target = ev.target;
                if (target instanceof HTMLElement) {
                    var details = target.closest("details");
                    if (details && !details.open) {
                        details.open = true;
                    }
                }
            },
            true
        );

        playerForm.addEventListener("submit", function () {
            isSubmitting = true;
        });

        var redirectInput = playerForm.querySelector('input[name="_unsaved_redirect_to"]');
        if (!redirectInput) {
            redirectInput = document.createElement("input");
            redirectInput.type = "hidden";
            redirectInput.name = "_unsaved_redirect_to";
            redirectInput.value = "";
            playerForm.appendChild(redirectInput);
        }

        var submitButtons = playerForm.querySelectorAll(
            'input[type="submit"], button[type="submit"]'
        );
        for (var bIdx = 0; bIdx < submitButtons.length; bIdx++) {
            submitButtons[bIdx].addEventListener("click", function () {
                redirectInput.value = "";
            });
        }

        var defaultSaveBtn = playerForm.querySelector(
            'input[name="_save"], button[name="_save"]'
        );

        // Модальное окно подтверждения при уходе со страницы
        var backdrop = createEl("div", "", "upa-unsaved-backdrop");
        backdrop.hidden = true;
        backdrop.setAttribute("role", "dialog");
        backdrop.setAttribute("aria-modal", "true");
        backdrop.setAttribute("aria-labelledby", "upa-unsaved-title");
        backdrop.setAttribute("aria-describedby", "upa-unsaved-desc");

        var dialog = createEl("div", "", "upa-unsaved-dialog");
        var head = createEl("div", "", "upa-unsaved-head");
        var icon = createEl("span", "!", "upa-unsaved-icon");
        icon.setAttribute("aria-hidden", "true");
        var title = createEl("h3", "Несохранённые изменения", "upa-unsaved-title");
        title.id = "upa-unsaved-title";
        head.appendChild(icon);
        head.appendChild(title);

        var descText = isAddForm
            ? "Вы начали заполнять карточку нового игрока, но ещё не сохранили её. Сохранить карточку перед уходом со страницы?"
            : "В карточке игрока есть несохранённые изменения. Сохранить их перед уходом со страницы?";
        var desc = createEl("p", descText, "upa-unsaved-text");
        desc.id = "upa-unsaved-desc";

        var actions = createEl("div", "", "upa-unsaved-actions");

        function closeModal() {
            backdrop.classList.remove("is-open");
            backdrop.hidden = true;
            pendingHref = "";
            if (lastFocused && typeof lastFocused.focus === "function") {
                lastFocused.focus();
            }
            lastFocused = null;
        }

        function makeActionBtn(label, className, handler) {
            var button = createEl("button", label, className);
            button.type = "button";
            button.addEventListener("click", handler);
            return button;
        }

        var saveAndLeaveBtn = makeActionBtn(
            "Сохранить и перейти",
            "upa-unsaved-btn upa-unsaved-btn--save",
            function () {
                var targetUrl = pendingHref;
                closeModal();
                redirectInput.value = targetUrl;

                if (typeof playerForm.requestSubmit === "function") {
                    if (defaultSaveBtn) {
                        playerForm.requestSubmit(defaultSaveBtn);
                    } else {
                        playerForm.requestSubmit();
                    }
                    if (!isSubmitting) {
                        redirectInput.value = "";
                    }
                } else {
                    if (window.SelectBox) {
                        var chosenSelects = playerForm.querySelectorAll(
                            '.selector-chosen select[id$="_to"]'
                        );
                        for (var k = 0; k < chosenSelects.length; k++) {
                            window.SelectBox.filter(chosenSelects[k].id, "");
                            window.SelectBox.select_all(chosenSelects[k].id);
                        }
                    }
                    isSubmitting = true;
                    playerForm.submit();
                }
            }
        );

        var discardAndLeaveBtn = makeActionBtn(
            "Не сохранять и выйти",
            "upa-unsaved-btn upa-unsaved-btn--discard",
            function () {
                var targetUrl = pendingHref;
                isSubmitting = true;
                closeModal();
                if (targetUrl) {
                    window.location.assign(targetUrl);
                }
            }
        );

        var stayBtn = makeActionBtn(
            "Остаться в карточке",
            "upa-unsaved-btn upa-unsaved-btn--stay",
            closeModal
        );

        var focusableButtons = [saveAndLeaveBtn, discardAndLeaveBtn, stayBtn];

        actions.appendChild(saveAndLeaveBtn);
        actions.appendChild(discardAndLeaveBtn);
        actions.appendChild(stayBtn);

        dialog.appendChild(head);
        dialog.appendChild(desc);
        dialog.appendChild(actions);
        backdrop.appendChild(dialog);
        document.body.appendChild(backdrop);

        function openModal(href) {
            pendingHref = href;
            lastFocused = document.activeElement;
            backdrop.hidden = false;
            requestAnimationFrame(function () {
                backdrop.classList.add("is-open");
                saveAndLeaveBtn.focus();
            });
        }

        backdrop.addEventListener("click", function (ev) {
            if (ev.target === backdrop) {
                closeModal();
            }
        });

        document.addEventListener("keydown", function (ev) {
            if (backdrop.hidden) return;
            if (ev.key === "Escape") {
                ev.preventDefault();
                closeModal();
                return;
            }
            if (ev.key === "Tab") {
                var currentIdx = focusableButtons.indexOf(document.activeElement);
                if (ev.shiftKey) {
                    if (currentIdx <= 0) {
                        ev.preventDefault();
                        focusableButtons[focusableButtons.length - 1].focus();
                    }
                } else if (currentIdx === focusableButtons.length - 1) {
                    ev.preventDefault();
                    focusableButtons[0].focus();
                }
            }
        });

        // Перехват переходов по ссылкам внутри админки
        document.addEventListener(
            "click",
            function (ev) {
                if (isSubmitting || !isDirty()) return;
                if (ev.defaultPrevented) return;
                if (
                    ev.button !== 0 ||
                    ev.metaKey ||
                    ev.ctrlKey ||
                    ev.shiftKey ||
                    ev.altKey
                ) {
                    return;
                }

                var target = ev.target;
                if (!(target instanceof Element)) return;
                var link = target.closest("a[href]");
                if (!link) return;

                if (
                    link.closest(".upa-unsaved-backdrop") ||
                    link.closest(".selector") ||
                    link.closest(".add-row") ||
                    link.closest(".datetimeshortcuts") ||
                    link.classList.contains("inline-deletelink")
                ) {
                    return;
                }

                if (link.target && link.target.toLowerCase() === "_blank") return;
                if (link.hasAttribute("download")) return;

                var rawHref = (link.getAttribute("href") || "").trim();
                var lowerHref = rawHref.toLowerCase();
                if (
                    !rawHref ||
                    rawHref.charAt(0) === "#" ||
                    lowerHref.indexOf("javascript:") === 0 ||
                    lowerHref.indexOf("tel:") === 0 ||
                    lowerHref.indexOf("mailto:") === 0
                ) {
                    return;
                }

                ev.preventDefault();
                openModal(link.href);
            },
            true
        );

        // Предупреждение браузера при закрытии вкладки, F5 или системной кнопке «Назад»
        window.addEventListener("beforeunload", function (ev) {
            if (isSubmitting || !isDirty()) return;
            ev.preventDefault();
            ev.returnValue = "";
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initUnsavedGuard);
    } else {
        initUnsavedGuard();
    }
})();
