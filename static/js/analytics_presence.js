/**
 * Визиты и клики для собственной аналитики (apps.analytics).
 *
 * Просмотры страниц сервер записывает сам. Скрипт экономит запросы и шлёт их,
 * только когда без них статистика была бы неправдой:
 *  - раз в две минуты, пока вкладка видна и человек ею пользуется;
 *  - при уходе с сайта или сворачивании вкладки, чтобы учесть последнюю страницу;
 *  - один раз, если сервер не мог записать страницу: она открылась до согласия
 *    на cookie или была загружена браузером заранее;
 *  - при клике по элементу с data-analytics или data-metrika-goal.
 *
 * Всё работает только после согласия на cookie (cookie_consent=true).
 * Сервер дополнительно проверяет согласие и игнорирует запросы без него.
 */
(function () {
    'use strict';

    var HEARTBEAT_MS = 120000;
    var IDLE_MS = 300000;
    var LEAVE_MIN_MS = 10000;
    var INTERNAL_NAVIGATION_MS = 5000;
    var PRESENCE_URL = '/api/analytics/presence/';
    var EVENT_URL = '/api/analytics/event/';
    var EVENT_NAME_RE = /^[A-Za-z0-9_.:-]{1,64}$/;
    var ACTIVITY_EVENTS = ['pointerdown', 'pointermove', 'keydown', 'scroll', 'touchstart'];

    var started = false;
    var lastActivity = Date.now();
    var lastSent = Date.now();
    var internalNavigationAt = 0;
    var tabletReported = false;

    function consentGiven() {
        return ('; ' + document.cookie + ';').indexOf('; cookie_consent=true;') !== -1;
    }

    // iPad представляется компьютером, его выдаёт только сенсорный экран.
    function isDisguisedTablet() {
        return navigator.maxTouchPoints > 1 && /Macintosh/.test(navigator.userAgent);
    }

    function loadedAhead() {
        var entry = window.performance && performance.getEntriesByType
            ? performance.getEntriesByType('navigation')[0]
            : null;
        return !!entry && (entry.activationStart > 0 || entry.deliveryType === 'navigational-prefetch');
    }

    function send(url, params) {
        var query = new URLSearchParams();
        Object.keys(params).forEach(function (key) {
            if (params[key]) {
                query.set(key, params[key]);
            }
        });
        // keepalive доставляет запрос, даже если страница уже закрывается.
        fetch(url + '?' + query.toString(), {
            keepalive: true,
            credentials: 'same-origin',
            cache: 'no-store'
        }).catch(function () { /* статистика не должна мешать странице */ });
    }

    function sendPresence(isUnrecordedView) {
        // Планшет сообщаем один раз за страницу, чтобы не нагружать базу.
        var reportTablet = !tabletReported && isDisguisedTablet();
        tabletReported = tabletReported || reportTablet;
        lastSent = Date.now();
        send(PRESENCE_URL, {
            p: window.location.pathname,
            t: (document.title || '').slice(0, 200),
            v: isUnrecordedView ? '1' : '',
            r: isUnrecordedView ? document.referrer : '',
            d: reportTablet ? 'tablet' : ''
        });
    }

    function isActive() {
        return Date.now() - lastActivity < IDLE_MS;
    }

    function onHeartbeat() {
        if (document.visibilityState === 'visible' && isActive()) {
            sendPresence(false);
        }
    }

    function onVisibilityChange() {
        var now = Date.now();
        if (document.visibilityState === 'visible') {
            lastActivity = now;
            if (now - lastSent >= HEARTBEAT_MS) {
                sendPresence(false);
            }
            return;
        }
        // Следующую страницу сайта сервер запишет сам, лишний запрос не нужен.
        var staysOnSite = now - internalNavigationAt < INTERNAL_NAVIGATION_MS;
        if (!staysOnSite && isActive() && now - lastSent >= LEAVE_MIN_MS) {
            sendPresence(false);
        }
    }

    function start(isUnrecordedView) {
        if (started || !consentGiven()) {
            return;
        }
        started = true;
        if (isUnrecordedView) {
            sendPresence(true);
        }
        ACTIVITY_EVENTS.forEach(function (name) {
            document.addEventListener(name, function () { lastActivity = Date.now(); }, {passive: true, capture: true});
        });
        document.addEventListener('visibilitychange', onVisibilityChange);
        window.setInterval(onHeartbeat, HEARTBEAT_MS);
    }

    function sendClickEvent(name) {
        if (started && EVENT_NAME_RE.test(name)) {
            send(EVENT_URL, {e: name, p: window.location.pathname});
        }
    }

    function onDocumentClick(event) {
        var target = event.target;
        if (!started || !target || !target.closest) {
            return;
        }
        var link = target.closest('a[href]');
        if (link && link.origin === window.location.origin && link.target !== '_blank') {
            internalNavigationAt = Date.now();
        }
        var marked = target.closest('[data-analytics], [data-metrika-goal]');
        if (marked) {
            sendClickEvent((marked.dataset.analytics || marked.dataset.metrikaGoal || '').trim());
        }
    }

    window.addEventListener('cookie_consent_accepted', function () { start(true); });
    document.addEventListener('click', onDocumentClick, true);
    document.addEventListener('submit', function () { internalNavigationAt = Date.now(); }, true);

    if (document.prerendering) {
        document.addEventListener('prerenderingchange', function () { start(true); }, {once: true});
    } else {
        start(loadedAhead());
    }
})();
