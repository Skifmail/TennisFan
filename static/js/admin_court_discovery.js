/**
 * Скрипт страницы автопоиска кортов в Django Admin.
 * 1. Автоматически обновляет список запусков, пока есть активный фоновый поиск,
 *    не прерывая ввод пользователя в форме запуска.
 * 2. Обновляет живую подсказку по пагинации, пропуску существующих и лимитам API.
 * 3. Обрабатывает всплывающие подсказки (?) и кнопки «Со стр. N →» в истории запусков.
 */
(function () {
    "use strict";

    var REFRESH_INTERVAL_MS = 6000;

    function initAutoRefresh() {
        var shell = document.querySelector(".cd-shell[data-has-running='1']");
        if (!shell) return;

        var form = document.getElementById("cd-launch-form");
        var cityInput = document.getElementById("id_discovery_city");

        var timer = window.setInterval(function () {
            if (document.hidden) return;
            if (form && form.contains(document.activeElement)) return;
            if (cityInput && cityInput.value.trim().length > 0) return;

            window.clearInterval(timer);
            window.location.reload();
        }, REFRESH_INTERVAL_MS);
    }

    function initTooltips() {
        var tips = document.querySelectorAll(".cd-tip");
        if (!tips.length) return;

        function closeAll(except) {
            tips.forEach(function (tip) {
                if (tip !== except) {
                    tip.classList.remove("is-open");
                }
            });
        }

        tips.forEach(function (tip) {
            var btn = tip.querySelector(".cd-tip-btn");
            if (!btn) return;
            btn.addEventListener("click", function (event) {
                event.preventDefault();
                event.stopPropagation();
                var willOpen = !tip.classList.contains("is-open");
                closeAll(willOpen ? tip : null);
                if (willOpen) {
                    tip.classList.add("is-open");
                }
            });
        });

        document.addEventListener("click", function (event) {
            if (!event.target || !event.target.closest(".cd-tip")) {
                closeAll(null);
            }
        });

        document.addEventListener("keydown", function (event) {
            if (event.key === "Escape") {
                closeAll(null);
            }
        });
    }

    function updateLaunchPreview() {
        var form = document.getElementById("cd-launch-form");
        var preview = document.getElementById("cd-launch-preview");
        if (!form || !preview) return;

        var providerEl = document.getElementById("id_discovery_provider");
        var limitEl = document.getElementById("id_discovery_limit");
        var startPageEl = document.getElementById("id_discovery_start_page");
        var skipEl = document.getElementById("id_discovery_skip_existing");

        var pageSize = parseInt(form.getAttribute("data-page-size") || "10", 10) || 10;
        var maxStartPage = parseInt(form.getAttribute("data-max-start-page") || "50", 10) || 50;
        var demoMaxPage = parseInt(form.getAttribute("data-twogis-demo-max-page") || "5", 10) || 5;

        var provider = providerEl ? providerEl.value : "2gis";
        var limit = Math.max(5, Math.min(100, parseInt((limitEl && limitEl.value) || "30", 10) || 30));
        var startPage = Math.max(
            1,
            Math.min(maxStartPage, parseInt((startPageEl && startPageEl.value) || "1", 10) || 1)
        );
        var skipExisting = !!(skipEl && skipEl.checked);
        var startPos = (startPage - 1) * pageSize + 1;

        var parts = [
            "Поиск начнётся со стр. " + startPage + " (примерно с " + startPos + "-й позиции, 1 стр. = " + pageSize + " орг.).",
        ];

        if (skipExisting) {
            parts.push(
                "Уже существующие на сайте корты и организации из прошлых запусков будут пропущены — поиск постарается набрать до " +
                    limit +
                    " новых площадок."
            );
        } else {
            parts.push(
                "Загрузит до " +
                    limit +
                    " организаций; совпадения с уже опубликованными кортами попадут в кандидаты со статусом «Дубль»."
            );
        }

        var isDemoWarning = provider === "2gis" && startPage > demoMaxPage;
        if (isDemoWarning) {
            parts.push(
                "Внимание: бесплатный демо-ключ 2ГИС отдаёт только страницы 1–" +
                    demoMaxPage +
                    " (до " +
                    demoMaxPage * pageSize +
                    " орг.). Для стр. " +
                    startPage +
                    " нужен коммерческий ключ 2ГИС или источник «Яндекс Поиск»."
            );
        } else if (provider === "2gis") {
            parts.push(
                "На демо-ключе 2ГИС доступны стр. 1–" +
                    demoMaxPage +
                    " (до " +
                    demoMaxPage * pageSize +
                    " орг.)."
            );
        }

        preview.textContent = parts.join(" ");
        preview.classList.toggle("cd-launch-preview--warn", isDemoWarning);
    }

    function initLaunchPreview() {
        var form = document.getElementById("cd-launch-form");
        if (!form) return;

        ["id_discovery_provider", "id_discovery_limit", "id_discovery_start_page", "id_discovery_skip_existing"].forEach(
            function (id) {
                var el = document.getElementById(id);
                if (!el) return;
                el.addEventListener("input", updateLaunchPreview);
                el.addEventListener("change", updateLaunchPreview);
            }
        );

        updateLaunchPreview();
    }

    function initContinueButtons() {
        var form = document.getElementById("cd-launch-form");
        if (!form) return;

        document.addEventListener("click", function (event) {
            var trigger = event.target && event.target.closest("a[data-cd-prefill-run='1']");
            if (!trigger) return;

            event.preventDefault();

            var cityInput = document.getElementById("id_discovery_city");
            var providerEl = document.getElementById("id_discovery_provider");
            var sportEl = document.getElementById("id_discovery_sport");
            var limitEl = document.getElementById("id_discovery_limit");
            var startPageEl = document.getElementById("id_discovery_start_page");
            var skipEl = document.getElementById("id_discovery_skip_existing");
            var useLlmEl = document.getElementById("id_discovery_use_llm");
            var banner = document.getElementById("cd-continue-banner");

            var runId = trigger.getAttribute("data-run-id") || "";
            var city = trigger.getAttribute("data-city") || "";
            var provider = trigger.getAttribute("data-provider") || "";
            var sport = trigger.getAttribute("data-sport") || "";
            var limit = trigger.getAttribute("data-limit") || "30";
            var nextPage = trigger.getAttribute("data-start-page") || "1";
            var useLlm = trigger.getAttribute("data-use-llm") === "1";

            if (cityInput) cityInput.value = city;
            if (providerEl && provider) providerEl.value = provider;
            if (sportEl && sport) sportEl.value = sport;
            if (limitEl) limitEl.value = limit;
            if (startPageEl) startPageEl.value = nextPage;
            if (skipEl) skipEl.checked = true;
            if (useLlmEl) useLlmEl.checked = useLlm;

            if (banner) {
                banner.textContent =
                    "Форма заполнена для продолжения запуска #" +
                    runId +
                    " (" +
                    city +
                    ") со стр. " +
                    nextPage +
                    " с пропуском уже существующих. Проверьте параметры и нажмите «Найти корты».";
                banner.hidden = false;
            }

            updateLaunchPreview();

            form.scrollIntoView({ behavior: "smooth", block: "center" });
            if (startPageEl) {
                startPageEl.focus({ preventScroll: true });
            }
        });
    }

    function init() {
        initAutoRefresh();
        initTooltips();
        initLaunchPreview();
        initContinueButtons();
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
