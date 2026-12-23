/**
 * Подсказки карточки рейтинга («Балл», «Чемпион сезона») на сенсорных экранах.
 *
 * Вся карточка — ссылка на профиль, а наведения на телефоне нет, поэтому касание
 * элемента [data-rank-hint] открывает подсказку вместо перехода. Мышью подсказку показывает CSS,
 * а клик, как и раньше, ведёт в профиль. Обработчик висит на document: топ на
 * главной перерисовывается при переключении вида спорта.
 */
(function () {
    'use strict';

    var OPEN_CLASS = 'is-hint-open';

    function isTouch(event) {
        return event.pointerType === 'touch' || window.matchMedia('(hover: none)').matches;
    }

    function closeAll(except) {
        document.querySelectorAll('.' + OPEN_CLASS).forEach(function (trigger) {
            if (trigger !== except) {
                trigger.classList.remove(OPEN_CLASS);
            }
        });
    }

    document.addEventListener('click', function (event) {
        var trigger = event.target instanceof Element
            ? event.target.closest('[data-rank-hint]')
            : null;
        closeAll(trigger);
        if (!trigger || !isTouch(event)) {
            return;
        }
        event.preventDefault();
        trigger.classList.toggle(OPEN_CLASS);
    }, true);
})();
