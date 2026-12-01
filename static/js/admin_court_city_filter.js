/* Фильтр кортов по городам: Select2 с поиском и множественным выбором. */
(function () {
    "use strict";

    function initCourtCityFilter() {
        if (typeof django === "undefined" || !django.jQuery) {
            return;
        }
        var $ = django.jQuery;
        $(".court-city-filter__select").each(function () {
            var $select = $(this);
            if ($select.hasClass("select2-hidden-accessible")) {
                return;
            }
            $select.select2({
                theme: "admin-autocomplete",
                width: "100%",
                language: "ru",
                placeholder: $select.data("placeholder") || "Введите город",
                allowClear: true,
                closeOnSelect: false
            });
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", initCourtCityFilter);
    } else {
        initCourtCityFilter();
    }
})();
