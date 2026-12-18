/**
 * Присутствие и клики для собственной аналитики (apps.analytics).
 *
 * Сервер записывает просмотр страницы сам, а этот скрипт:
 *  - раз в минуту, пока вкладка видима, шлёт heartbeat «онлайн сейчас»
 *    с текущим путём и заголовком страницы;
 *  - отправляет события клика для элементов с атрибутом data-analytics="имя".
 *
 * Всё работает только после согласия на cookie (cookie_consent=true).
 * Сервер дополнительно проверяет согласие и игнорирует запросы без него.
 */
(function () {
    'use strict';

    var HEARTBEAT_MS = 60000;
    var PRESENCE_URL = '/api/analytics/presence/';
    var EVENT_URL = '/api/analytics/event/';
    var EVENT_NAME_RE = /^[A-Za-z0-9_.:-]{1,64}$/;

    var started = false;
    var timer = null;

    function consentGiven() {
        return ('; ' + document.cookie + ';').indexOf('; cookie_consent=true;') !== -1;
    }

    function sendGet(url, params) {
        var query = [];
        for (var key in params) {
            if (!Object.prototype.hasOwnProperty.call(params, key)) {
                continue;
            }
            var value = params[key];
            if (value === undefined || value === null || value === '') {
                continue;
            }
            query.push(encodeURIComponent(key) + '=' + encodeURIComponent(String(value)));
        }
        if (!query.length) {
            return;
        }
        var image = new Image(1, 1);
        image.src = url + '?' + query.join('&') + '&_=' + Date.now();
    }

    function sendPresence() {
        if (!started || document.visibilityState === 'hidden') {
            return;
        }
        sendGet(PRESENCE_URL, {
            p: window.location.pathname,
            t: (document.title || '').slice(0, 200)
        });
    }

    function start() {
        if (started || !consentGiven()) {
            return;
        }
        started = true;
        sendPresence();
        timer = window.setInterval(sendPresence, HEARTBEAT_MS);
        document.addEventListener('visibilitychange', function () {
            if (document.visibilityState === 'visible') {
                sendPresence();
            }
        });
    }

    function sendClickEvent(name) {
        if (!started || !EVENT_NAME_RE.test(name)) {
            return;
        }
        sendGet(EVENT_URL, {e: name, p: window.location.pathname});
    }

    function onDocumentClick(event) {
        if (!started) {
            return;
        }
        var target = event.target;
        if (!target || !target.closest) {
            return;
        }
        var element = target.closest('[data-analytics]');
        if (!element) {
            return;
        }
        var name = (element.getAttribute('data-analytics') || '').trim();
        sendClickEvent(name);
    }

    window.addEventListener('cookie_consent_accepted', start);
    document.addEventListener('click', onDocumentClick, true);

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', start);
    } else {
        start();
    }

    window.analyticsTrackEvent = function (name) {
        sendClickEvent(String(name || '').trim());
    };
})();
