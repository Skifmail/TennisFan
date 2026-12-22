/**
 * Поля телефона с выбором страны и международным форматом номера.
 *
 * Класс .js-phone-input инициализирует intl-tel-input: выпадающий список
 * стран с флагом, названием и кодом "+...", маску и проверку номера.
 * Перед отправкой формы значение поля заменяется на E.164 (+<код><номер>),
 * чтобы сервер однозначно понимал выбранную страну.
 */
(function () {
    "use strict";

    var UI_TRANSLATIONS = {
        selectedCountryAriaLabel:
            "Изменить страну для номера телефона, выбрана ${countryName} (${dialCode})",
        noCountrySelected: "Выберите страну для номера телефона",
        countryListAriaLabel: "Список стран",
        searchPlaceholder: "Поиск по стране или коду",
        clearSearchAriaLabel: "Очистить поиск",
        closeCountrySelectorAriaLabel: "Закрыть",
        searchEmptyState: "Стран не найдено",
        searchSummaryAria: function (count) {
            if (count === 0) return "Стран не найдено";
            var mod10 = count % 10;
            var mod100 = count % 100;
            if (mod10 === 1 && mod100 !== 11) {
                return "Найдена " + count + " страна";
            }
            var isFew = mod10 >= 2 && mod10 <= 4 && !(mod100 >= 12 && mod100 <= 14);
            if (isFew) {
                return "Найдено " + count + " страны";
            }
            return "Найдено " + count + " стран";
        }
    };

    var instances = new WeakMap();
    var pendingSubmitBindings = [];

    /**
     * Определить стартовую страну для поля телефона (по data-атрибуту или полю country формы).
     * @param {HTMLInputElement} input
     * @returns {string}
     */
    function resolveInitialCountry(input) {
        var attr = (input.getAttribute("data-initial-country") || "").trim().toLowerCase();
        if (attr) return attr;
        var form = input.closest("form");
        if (form) {
            var countryField = form.querySelector('select[name="country"], input[name="country"]');
            if (countryField && countryField.value) {
                var candidate = String(countryField.value).trim().toLowerCase();
                if (candidate.length === 2) return candidate;
            }
        }
        return "ru";
    }

    /**
     * Инициализировать одно поле телефона.
     * @param {HTMLInputElement} input
     */
    function applyToInput(input) {
        if (!input || input.type === "hidden") return;
        if (!window.intlTelInput) return;

        var iti = window.intlTelInput(input, {
            initialCountry: resolveInitialCountry(input),
            countryNameLocale: "ru",
            separateDialCode: true,
            countrySearch: true,
            countrySelectorMode: "AUTO",
            placeholderNumberPolicy: "AGGRESSIVE",
            uiTranslations: UI_TRANSLATIONS
        });
        instances.set(input, iti);
        pendingSubmitBindings.push({ input: input, iti: iti });
    }

    /**
     * Подписать формы на подстановку E.164 перед отправкой.
     */
    function bindSubmitHandlers() {
        pendingSubmitBindings.forEach(function (entry) {
            var input = entry.input;
            var iti = entry.iti;
            var form = input.closest("form");
            if (!form) return;
            form.addEventListener("submit", function (event) {
                // Если другой обработчик отменил отправку (например, шаг формы),
                // не подменяем видимый номер на E.164.
                if (event.defaultPrevented) return;
                var number = iti.getNumber();
                if (number) {
                    input.value = number;
                }
            });
        });
        pendingSubmitBindings = [];
    }

    function initPhoneInputs() {
        document.querySelectorAll(".js-phone-input").forEach(applyToInput);
    }

    /**
     * Публичный помощник для валидации на страницах с формой регистрации.
     */
    window.TennisFanPhone = {
        /**
         * @param {HTMLInputElement|null} input
         * @returns {object|null}
         */
        getInstance: function (input) {
            return input ? instances.get(input) || null : null;
        },
        /**
         * Проверить номер с учётом выбранной страны.
         * @param {HTMLInputElement|null} input
         * @returns {boolean|null} null, если библиотека недоступна.
         */
        isValid: function (input) {
            var iti = this.getInstance(input);
            return iti ? iti.isValidNumber() === true : null;
        },
        /**
         * Вернуть номер в формате E.164.
         * @param {HTMLInputElement|null} input
         * @returns {string}
         */
        toE164: function (input) {
            var iti = this.getInstance(input);
            return iti ? iti.getNumber() : "";
        },
        /**
         * Переключить выбранную страну у поля телефона по коду ISO 3166-1 alpha-2.
         * @param {HTMLInputElement|null} input
         * @param {string} iso2
         * @returns {boolean}
         */
        setCountry: function (input, iso2) {
            var iti = this.getInstance(input);
            if (!iti || !iso2) return false;
            var code = String(iso2).trim().toLowerCase();
            if (!code) return false;
            try {
                if (typeof iti.setSelectedCountry === "function") {
                    iti.setSelectedCountry(code);
                    return true;
                }
                if (typeof iti.setCountry === "function") {
                    iti.setCountry(code);
                    return true;
                }
            } catch (_err) {
                return false;
            }
            return false;
        },
        /**
         * Получить текущий двухбуквенный код страны поля телефона.
         * @param {HTMLInputElement|null} input
         * @returns {string}
         */
        getCountry: function (input) {
            var iti = this.getInstance(input);
            if (!iti || typeof iti.getSelectedCountry !== "function") return "";
            var selected = iti.getSelectedCountry();
            return selected && selected.iso2 ? String(selected.iso2).toUpperCase() : "";
        }
    };

    // Скрипт подключён с defer: DOM уже разобран, инициализируем поля сразу,
    // чтобы обработчики ввода intl-tel-input сработали раньше обработчиков
    // страницы. Привязку submit откладываем до DOMContentLoaded, чтобы она
    // шла после обработчиков самой формы.
    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", function () {
            initPhoneInputs();
            bindSubmitHandlers();
        });
    } else {
        initPhoneInputs();
        document.addEventListener("DOMContentLoaded", bindSubmitHandlers);
    }
})();
