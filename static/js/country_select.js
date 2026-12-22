/**
 * Кастомный выпадающий список стран с флагами (.iti__flag) и быстрым поиском.
 *
 * Прогрессивно улучшает нативный <select class="js-country-select">:
 * - отображает флаг выбранной страны и русское название (по умолчанию «Российская Федерация»);
 * - позволяет искать по русскому названию, коду ISO и популярным синонимам;
 * - автоматически переключает связанное поле телефона (.js-phone-input) на выбранную страну.
 */
(function () {
    "use strict";

    var SEARCH_ALIASES = {
        RU: "россия рф russia russian federation",
        BY: "белоруссия республика беларусь belarus",
        KZ: "казахстан kazakhstan",
        UZ: "узбекистан uzbekistan",
        AM: "армения armenia",
        GE: "грузия georgia",
        AZ: "азербайджан azerbaijan",
        KG: "кыргызстан киргизская республика kyrgyzstan",
        MD: "молдавия moldova",
        RS: "сербия serbia",
        ME: "черногория montenegro",
        TR: "турция turkey turkiye",
        CY: "кипр cyprus",
        AE: "объединенные арабские эмираты эмираты дубай uae united arab emirates",
        US: "сша америка соединенные штаты америки usa united states",
        GB: "англия великобритания соединенное королевство uk united kingdom britain",
        DE: "германия фрг germany",
        FR: "франция france",
        ES: "испания spain",
        IT: "италия italy",
        CH: "швейцария switzerland",
        TH: "тайланд таиланд thailand",
        CN: "кнр китай china",
        KR: "южная корея south korea",
        ZA: "юар south africa"
    };

    function normalizeSearch(value) {
        return String(value || "")
            .toLowerCase()
            .replace(/ё/g, "е")
            .trim();
    }

    /**
     * Синхронизировать поле телефона с выбранным кодом страны.
     * @param {HTMLSelectElement} select
     */
    function syncPhoneCountry(select) {
        if (!window.TennisFanPhone || !select || !select.value) return;
        var form = select.closest("form") || document;
        var strictTargetSelector = select.getAttribute("data-sync-phone");
        var emptyOnlySelector = select.getAttribute("data-sync-phone-if-empty");

        if (strictTargetSelector) {
            var phoneEl = form.querySelector(strictTargetSelector) || document.querySelector(strictTargetSelector);
            if (phoneEl) {
                window.TennisFanPhone.setCountry(phoneEl, select.value);
            }
            return;
        }

        if (emptyOnlySelector) {
            var optionalPhoneEl =
                form.querySelector(emptyOnlySelector) || document.querySelector(emptyOnlySelector);
            if (optionalPhoneEl && !(optionalPhoneEl.value || "").trim()) {
                window.TennisFanPhone.setCountry(optionalPhoneEl, select.value);
            }
        }
    }

    /**
     * Подключить выпадающий список с флагами и поиском к одному <select>.
     * @param {HTMLSelectElement} select
     */
    function enhanceSelect(select) {
        if (!select || select.dataset.countryEnhanced === "1") return;
        select.dataset.countryEnhanced = "1";

        var optionsData = [];
        for (var i = 0; i < select.options.length; i++) {
            var opt = select.options[i];
            if (!opt.value) continue;
            var code = String(opt.value).trim().toUpperCase();
            var label = String(opt.textContent || "").trim();
            var aliases = SEARCH_ALIASES[code] || "";
            optionsData.push({
                code: code,
                codeLower: code.toLowerCase(),
                label: label,
                searchText: normalizeSearch(label + " " + code + " " + aliases)
            });
        }
        if (!optionsData.length) return;

        var wrapper = document.createElement("div");
        wrapper.className = "country-select";
        select.parentNode.insertBefore(wrapper, select);
        wrapper.appendChild(select);
        select.classList.add("country-select__native");
        select.setAttribute("tabindex", "-1");
        select.setAttribute("aria-hidden", "true");

        var trigger = document.createElement("button");
        trigger.type = "button";
        trigger.className = "form-control country-select__trigger";
        trigger.setAttribute("aria-haspopup", "listbox");
        trigger.setAttribute("aria-expanded", "false");

        var triggerFlag = document.createElement("span");
        triggerFlag.className = "iti__flag country-select__flag";
        triggerFlag.setAttribute("aria-hidden", "true");

        var triggerLabel = document.createElement("span");
        triggerLabel.className = "country-select__label";

        var triggerArrow = document.createElement("span");
        triggerArrow.className = "country-select__arrow";
        triggerArrow.setAttribute("aria-hidden", "true");

        trigger.appendChild(triggerFlag);
        trigger.appendChild(triggerLabel);
        trigger.appendChild(triggerArrow);
        wrapper.appendChild(trigger);

        var dropdown = document.createElement("div");
        dropdown.className = "country-select__dropdown";
        dropdown.hidden = true;

        var searchWrap = document.createElement("div");
        searchWrap.className = "country-select__search-wrap";

        var searchInput = document.createElement("input");
        searchInput.type = "search";
        searchInput.className = "country-select__search";
        searchInput.placeholder = "Поиск страны...";
        searchInput.autocomplete = "off";
        searchInput.setAttribute("aria-label", "Поиск страны");
        searchWrap.appendChild(searchInput);

        var list = document.createElement("div");
        list.className = "country-select__list";
        list.setAttribute("role", "listbox");
        if (select.id) {
            list.id = select.id + "-listbox";
            trigger.setAttribute("aria-controls", list.id);
        }

        dropdown.appendChild(searchWrap);
        dropdown.appendChild(list);
        wrapper.appendChild(dropdown);

        var activeIndex = -1;
        var filteredItems = optionsData.slice();

        function findOptionByCode(code) {
            var upper = String(code || "").toUpperCase();
            for (var idx = 0; idx < optionsData.length; idx++) {
                if (optionsData[idx].code === upper) return optionsData[idx];
            }
            return optionsData[0];
        }

        function updateTriggerDisplay() {
            var current = findOptionByCode(select.value);
            if (!current) return;
            triggerFlag.className = "iti__flag iti__" + current.codeLower + " country-select__flag";
            triggerLabel.textContent = current.label;
            trigger.setAttribute("aria-label", "Страна: " + current.label);
        }

        function renderOptions(query) {
            var q = normalizeSearch(query);
            filteredItems = q
                ? optionsData.filter(function (item) {
                      return item.searchText.indexOf(q) !== -1;
                  })
                : optionsData.slice();

            list.innerHTML = "";
            if (!filteredItems.length) {
                var empty = document.createElement("div");
                empty.className = "country-select__empty";
                empty.textContent = "Стран не найдено";
                list.appendChild(empty);
                activeIndex = -1;
                return;
            }

            var currentCode = String(select.value || "").toUpperCase();
            activeIndex = 0;
            filteredItems.forEach(function (item, idx) {
                var row = document.createElement("div");
                row.className = "country-select__option";
                row.setAttribute("role", "option");
                row.setAttribute("data-value", item.code);
                var isSelected = item.code === currentCode;
                row.setAttribute("aria-selected", isSelected ? "true" : "false");
                if (isSelected) {
                    row.classList.add("is-selected");
                    activeIndex = idx;
                }

                var flag = document.createElement("span");
                flag.className = "iti__flag iti__" + item.codeLower + " country-select__flag";
                flag.setAttribute("aria-hidden", "true");

                var name = document.createElement("span");
                name.className = "country-select__option-name";
                name.textContent = item.label;

                row.appendChild(flag);
                row.appendChild(name);

                row.addEventListener("mousedown", function (e) {
                    e.preventDefault();
                });
                row.addEventListener("click", function () {
                    chooseCountry(item.code, true);
                });
                row.addEventListener("mouseenter", function () {
                    setActive(idx, false);
                });

                list.appendChild(row);
            });

            setActive(activeIndex, true);
        }

        function setActive(index, scrollIntoView) {
            var rows = list.querySelectorAll(".country-select__option");
            if (!rows.length) {
                activeIndex = -1;
                return;
            }
            activeIndex = Math.max(0, Math.min(index, rows.length - 1));
            rows.forEach(function (row, idx) {
                row.classList.toggle("is-active", idx === activeIndex);
            });
            if (scrollIntoView && rows[activeIndex]) {
                rows[activeIndex].scrollIntoView({ block: "nearest" });
            }
        }

        function openDropdown() {
            if (!dropdown.hidden) return;
            dropdown.hidden = false;
            wrapper.classList.add("is-open");
            trigger.setAttribute("aria-expanded", "true");
            searchInput.value = "";
            renderOptions("");
            window.setTimeout(function () {
                searchInput.focus({ preventScroll: true });
            }, 0);
        }

        function closeDropdown(restoreFocus) {
            if (dropdown.hidden) return;
            dropdown.hidden = true;
            wrapper.classList.remove("is-open");
            trigger.setAttribute("aria-expanded", "false");
            if (restoreFocus) {
                trigger.focus({ preventScroll: true });
            }
        }

        function chooseCountry(code, closeAfter) {
            var changed = String(select.value).toUpperCase() !== String(code).toUpperCase();
            select.value = code;
            updateTriggerDisplay();
            if (closeAfter) {
                closeDropdown(true);
            }
            if (changed) {
                select.dispatchEvent(new Event("input", { bubbles: true }));
                select.dispatchEvent(new Event("change", { bubbles: true }));
            } else {
                syncPhoneCountry(select);
            }
        }

        trigger.addEventListener("click", function () {
            if (dropdown.hidden) {
                openDropdown();
            } else {
                closeDropdown(false);
            }
        });

        trigger.addEventListener("keydown", function (e) {
            if (e.key === "ArrowDown" || e.key === "ArrowUp" || e.key === "Enter" || e.key === " ") {
                e.preventDefault();
                openDropdown();
            }
        });

        searchInput.addEventListener("input", function () {
            renderOptions(searchInput.value);
        });

        searchInput.addEventListener("keydown", function (e) {
            if (e.key === "ArrowDown") {
                e.preventDefault();
                setActive(activeIndex + 1, true);
                return;
            }
            if (e.key === "ArrowUp") {
                e.preventDefault();
                setActive(activeIndex - 1, true);
                return;
            }
            if (e.key === "Enter") {
                e.preventDefault();
                if (activeIndex >= 0 && filteredItems[activeIndex]) {
                    chooseCountry(filteredItems[activeIndex].code, true);
                }
                return;
            }
            if (e.key === "Escape") {
                e.preventDefault();
                closeDropdown(true);
                return;
            }
            if (e.key === "Tab") {
                closeDropdown(false);
            }
        });

        document.addEventListener("click", function (e) {
            if (!wrapper.contains(e.target)) {
                closeDropdown(false);
            }
        });

        if (select.id) {
            var associatedLabels = document.querySelectorAll('label[for="' + select.id + '"]');
            associatedLabels.forEach(function (lbl) {
                lbl.addEventListener("click", function (e) {
                    e.preventDefault();
                    trigger.focus();
                    openDropdown();
                });
            });
        }

        select.addEventListener("change", function () {
            updateTriggerDisplay();
            syncPhoneCountry(select);
        });

        updateTriggerDisplay();
    }

    function initCountrySelects() {
        document.querySelectorAll("select.js-country-select").forEach(enhanceSelect);
    }

    window.TennisFanCountrySelect = {
        init: initCountrySelects
    };

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initCountrySelects);
    } else {
        initCountrySelects();
    }
})();
