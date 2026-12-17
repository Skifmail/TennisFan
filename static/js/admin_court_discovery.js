/**
 * Скрипт страницы автопоиска кортов в Django Admin.
 * Автоматически обновляет список запусков, пока есть активный фоновый поиск,
 * не прерывая ввод пользователя в форме запуска.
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

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initAutoRefresh);
    } else {
        initAutoRefresh();
    }
})();
