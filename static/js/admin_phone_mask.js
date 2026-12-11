/**
 * Маска российского телефона в формах админки: +7 (999) 123-45-67.
 *
 * Код страны подставляется автоматически, после него можно ввести только
 * 10 цифр. Поле помечается классом .js-phone-ru.
 *
 * Уже сохранённый номер неправильной длины не переформатируется: его видно
 * как есть, чтобы опечатку можно было заметить и исправить.
 */
(function () {
    "use strict";

    var PREFIX = "+7";
    var NATIONAL_LENGTH = 10;
    var TOO_LONG_MESSAGE =
        "Слишком много цифр: после кода +7 может быть только 10 цифр номера.";

    function digitsOf(value) {
        return (value || "").replace(/\D/g, "");
    }

    /**
     * Цифры номера без кода страны.
     * @param {string} raw значение поля
     * @returns {string}
     */
    function nationalDigits(raw) {
        var value = (raw || "").trim();
        var digits = digitsOf(value);
        if (!digits) return "";
        // Одинокая 7 или 8 — это код страны, номер ещё не начат.
        if (value.charAt(0) !== "+" && (digits === "7" || digits === "8")) {
            return "";
        }
        // В поле уже стоит наш префикс +7 или пользователь начал ввод с плюса.
        if (value.charAt(0) === "+") {
            digits = digits.slice(1);
        } else if (digits.charAt(0) === "8") {
            // Пользователь начал ввод с 8 — это привычный код страны.
            digits = digits.slice(1);
        } else if (digits.length >= 11 && digits.charAt(0) === "7") {
            // Полный номер с кодом страны.
            digits = digits.slice(1);
        }
        if (!digits) return "";
        return digits.slice(0, NATIONAL_LENGTH);
    }

    /**
     * Собрать номер в читаемый вид.
     * @param {string} national цифры без кода страны
     * @returns {string}
     */
    function formatPhone(national) {
        var n = (national || "").slice(0, NATIONAL_LENGTH);
        if (!n) return "";
        var out = PREFIX + " (" + n.slice(0, 3);
        if (n.length >= 4) out += ") " + n.slice(3, 6);
        if (n.length >= 7) out += "-" + n.slice(6, 8);
        if (n.length >= 9) out += "-" + n.slice(8, 10);
        return out;
    }

    /**
     * Подсветить неполный или слишком длинный номер.
     * @param {HTMLInputElement} input поле телефона
     */
    function updateValidity(input) {
        var count = digitsOf(input.value).length;
        if (!count) {
            input.setCustomValidity("");
            return;
        }
        if (count === 11) {
            input.setCustomValidity("");
        } else if (count > 11) {
            input.setCustomValidity(TOO_LONG_MESSAGE);
        } else {
            input.setCustomValidity(
                "Введите номер полностью: 10 цифр после кода +7."
            );
        }
    }

    function applyToInput(input) {
        if (!input || input.type === "hidden") return;

        // Номер правильной длины сразу показываем в маске, неверный — как есть.
        var storedDigits = digitsOf(input.value);
        if (storedDigits.length === 10 || storedDigits.length === 11) {
            input.value = formatPhone(nationalDigits(input.value));
        }
        input.dataset.phoneDigits = String(digitsOf(input.value).length);
        updateValidity(input);

        input.addEventListener("input", function () {
            var count = digitsOf(this.value).length;
            var previous = parseInt(this.dataset.phoneDigits || "0", 10);
            // Уже сохранённый номер неправильной длины не трогаем: пусть видно,
            // сколько цифр набрано, и ошибка подскажет, что делать.
            if (count > 11 && previous > 11) {
                this.dataset.phoneDigits = String(count);
                updateValidity(this);
                return;
            }
            this.value = formatPhone(nationalDigits(this.value));
            this.setSelectionRange(this.value.length, this.value.length);
            this.dataset.phoneDigits = String(digitsOf(this.value).length);
            updateValidity(this);
        });

        input.addEventListener("paste", function (event) {
            var clipboard = event.clipboardData || window.clipboardData;
            var text = clipboard ? clipboard.getData("text") : "";
            if (digitsOf(text).length > 11) {
                // Длинный номер не обрезаем молча — показываем и подсвечиваем ошибку.
                event.preventDefault();
                this.value = text.trim();
                this.dataset.phoneDigits = String(digitsOf(this.value).length);
                this.setSelectionRange(this.value.length, this.value.length);
                updateValidity(this);
            }
        });

        input.addEventListener("blur", function () {
            updateValidity(this);
        });
    }

    document.addEventListener("DOMContentLoaded", function () {
        document.querySelectorAll(".js-phone-ru").forEach(applyToInput);
    });
})();
