(function () {
    'use strict';

    var panels = document.querySelectorAll('[data-sparring-map]');
    if (!panels.length) {
        return;
    }

    var YMAPS_SRC = 'https://api-maps.yandex.ru/2.1/';
    var ALL_CITIES_ZOOM = 7;
    var ymapsPromise = null;
    var markerIcon = null;

    function escapeHtml(value) {
        return String(value == null ? '' : value)
            .replaceAll('&', '&amp;')
            .replaceAll('<', '&lt;')
            .replaceAll('>', '&gt;')
            .replaceAll('"', '&quot;')
            .replaceAll("'", '&#39;');
    }

    function markerUrl() {
        if (markerIcon) {
            return markerIcon;
        }
        var svg = encodeURIComponent(
            "<svg xmlns='http://www.w3.org/2000/svg' width='52' height='52' viewBox='0 0 52 52'>" +
            "<circle cx='26' cy='26' r='21' fill='#2f8f46' stroke='#9df3aa' stroke-width='3'/>" +
            '</svg>'
        );
        markerIcon = 'data:image/svg+xml;charset=UTF-8,' + svg;
        return markerIcon;
    }

    function loadYmaps(apiKey) {
        if (window.ymaps && typeof window.ymaps.Map === 'function') {
            return Promise.resolve(window.ymaps);
        }
        if (ymapsPromise) {
            return ymapsPromise;
        }
        ymapsPromise = new Promise(function (resolve, reject) {
            var script = document.createElement('script');
            script.src = YMAPS_SRC + '?apikey=' + encodeURIComponent(apiKey) + '&lang=ru_RU';
            script.async = true;
            script.dataset.sparringYmaps = 'true';
            script.addEventListener('load', function () {
                if (!window.ymaps) {
                    reject(new Error('ymaps is unavailable'));
                    return;
                }
                window.ymaps.ready(function () {
                    resolve(window.ymaps);
                });
            });
            script.addEventListener('error', function () {
                reject(new Error('ymaps failed to load'));
            });
            document.head.appendChild(script);
        });
        return ymapsPromise;
    }

    function plural(count, one, few, many) {
        var value = Math.abs(count) % 100;
        var last = value % 10;
        if (value > 10 && value < 20) {
            return many;
        }
        if (last > 1 && last < 5) {
            return few;
        }
        if (last === 1) {
            return one;
        }
        return many;
    }

    function cityTitle(city, mode) {
        var count = mode === 'players'
            ? (city.players_total || 0)
            : mode === 'tournaments'
                ? (city.tournaments_total || 0)
                : (city.requests_total || 0);
        var label = city.is_local ? 'Ваш город' : '';
        var noun = mode === 'players'
            ? plural(count, 'игрок', 'игрока', 'игроков')
            : mode === 'tournaments'
                ? plural(count, 'турнир', 'турнира', 'турниров')
                : plural(count, 'заявка', 'заявки', 'заявок');
        return (
            '<div class="sparring-map-balloon__title">' +
            '<span class="sparring-map-balloon__city">' + escapeHtml(city.name) + '</span>' +
            (label ? '<span class="sparring-map-balloon__badge">' + label + '</span>' : '') +
            '<span class="sparring-map-balloon__count">' +
            escapeHtml(count) + ' ' + noun +
            '</span>' +
            '</div>'
        );
    }

    function playerRow(player, placeholder) {
        var avatar = player.avatar_url || placeholder;
        var meta = [];
        if (player.level) {
            meta.push(escapeHtml(player.level));
        }
        if (player.ntrp) {
            meta.push('NTRP ' + escapeHtml(player.ntrp.toFixed(2)));
        }
        if (player.points) {
            meta.push('FAN ' + escapeHtml(String(Math.round(player.points))));
        }
        var action = player.pending
            ? '<span class="sparring-map-balloon__pending">Отправлено</span>'
            : '<button type="button" class="sparring-map-balloon__invite" ' +
                'data-invite-trigger ' +
                'data-invite-id="' + escapeHtml(player.id) + '" ' +
                'data-invite-name="' + escapeHtml(player.name) + '" ' +
                'data-invite-city="' + escapeHtml(player.city || '') + '" ' +
                'data-invite-avatar="' + escapeHtml(player.avatar_url || '') + '" ' +
                'aria-haspopup="dialog">Пригласить</button>';
        return (
            '<li class="sparring-map-balloon__player">' +
            '<img class="sparring-map-balloon__avatar" src="' + escapeHtml(avatar) + '" alt="" width="36" height="36" loading="lazy">' +
            '<div class="sparring-map-balloon__person">' +
            '<span class="sparring-map-balloon__name">' + escapeHtml(player.name) + '</span>' +
            '<span class="sparring-map-balloon__meta">' + meta.join(' · ') + '</span>' +
            '</div>' +
            action +
            '</li>'
        );
    }

    function playerBalloon(city, placeholder) {
        var rows = (city.players || []).map(function (player) {
            return playerRow(player, placeholder);
        }).join('');
        return (
            '<div class="sparring-map-balloon">' +
            cityTitle(city, 'players') +
            '<ul class="sparring-map-balloon__list">' + rows + '</ul>' +
            '</div>'
        );
    }

    function requestRow(request) {
        var badge = request.is_friendly
            ? '<span class="sparring-map-balloon__badge sparring-map-balloon__badge--soft">Дружеский</span>'
            : '';
        return (
            '<li class="sparring-map-balloon__request">' +
            '<div class="sparring-map-balloon__person">' +
            '<span class="sparring-map-balloon__name">' + escapeHtml(request.author) + '</span>' +
            '<span class="sparring-map-balloon__meta">' +
            escapeHtml(request.label) + (request.level ? ' · ' + escapeHtml(request.level) : '') +
            '</span>' +
            '</div>' +
            badge +
            '<a class="sparring-map-balloon__open" href="' + escapeHtml(request.url) + '">Открыть</a>' +
            '</li>'
        );
    }

    function requestBalloon(city) {
        var rows = (city.requests || []).map(requestRow).join('');
        return (
            '<div class="sparring-map-balloon">' +
            cityTitle(city, 'requests') +
            '<ul class="sparring-map-balloon__list">' + rows + '</ul>' +
            '<a class="sparring-map-balloon__link" href="' + escapeHtml(city.city_url) + '">Показать заявки города</a>' +
            '</div>'
        );
    }

    function tournamentRow(tournament) {
        var meta = [];
        if (tournament.date) {
            meta.push(escapeHtml(tournament.date));
        }
        if (tournament.status) {
            meta.push(escapeHtml(tournament.status));
        }
        if (tournament.sport) {
            meta.push(escapeHtml(tournament.sport));
        }
        if (tournament.variant) {
            meta.push(escapeHtml(tournament.variant));
        }
        if (tournament.club) {
            meta.push(escapeHtml(tournament.club));
        }
        return (
            '<li class="sparring-map-balloon__request">' +
            '<div class="sparring-map-balloon__person">' +
            '<span class="sparring-map-balloon__name">' + escapeHtml(tournament.name) + '</span>' +
            '<span class="sparring-map-balloon__meta">' + meta.join(' · ') + '</span>' +
            '</div>' +
            '<a class="sparring-map-balloon__open" href="' + escapeHtml(tournament.url) + '">Открыть</a>' +
            '</li>'
        );
    }

    function tournamentBalloon(city) {
        var rows = (city.tournaments || []).map(tournamentRow).join('');
        return (
            '<div class="sparring-map-balloon">' +
            cityTitle(city, 'tournaments') +
            '<ul class="sparring-map-balloon__list">' + rows + '</ul>' +
            '<a class="sparring-map-balloon__link" href="' + escapeHtml(city.city_url) + '">Показать турниры города</a>' +
            '</div>'
        );
    }

    function buildStats(panel, cities, mode) {
        var stats = panel.querySelector('[data-map-stats]');
        if (!stats) {
            return;
        }
        var players = cities.reduce(function (sum, city) {
            return sum + (city.players_total || 0);
        }, 0);
        var requests = cities.reduce(function (sum, city) {
            return sum + (city.requests_total || 0);
        }, 0);
        var tournaments = cities.reduce(function (sum, city) {
            return sum + (city.tournaments_total || 0);
        }, 0);
        var citiesLabel = cities.length + ' ' + plural(cities.length, 'город', 'города', 'городов');
        if (mode === 'players') {
            stats.innerHTML =
                '<span>' + citiesLabel + '</span>' +
                '<span>' + players + ' ' + plural(players, 'игрок', 'игрока', 'игроков') + '</span>';
        } else if (mode === 'tournaments') {
            stats.innerHTML =
                '<span>' + citiesLabel + '</span>' +
                '<span>' + tournaments + ' ' + plural(tournaments, 'турнир', 'турнира', 'турниров') + '</span>';
        } else {
            stats.innerHTML =
                '<span>' + citiesLabel + '</span>' +
                '<span>' + requests + ' ' + plural(requests, 'заявка', 'заявки', 'заявок') + '</span>';
        }
        stats.hidden = false;
    }

    function createToolbar(panel) {
        var body = panel.querySelector('.sparring-map-panel__body');
        var canvas = panel.querySelector('[data-map-canvas]');
        if (!body || !canvas) {
            return null;
        }
        var toolbar = document.createElement('div');
        toolbar.className = 'sparring-map-panel__toolbar';
        toolbar.innerHTML =
            '<button type="button" class="sparring-map-panel__button" data-map-action="local">Мой город</button>' +
            '<button type="button" class="sparring-map-panel__button" data-map-action="all">Все города</button>';
        body.insertBefore(toolbar, canvas);
        return toolbar;
    }

    function initPanel(panel) {
        if (panel.dataset.mapReady === 'true') {
            return;
        }
        panel.dataset.mapReady = 'true';

        var canvas = panel.querySelector('[data-map-canvas]');
        var status = panel.querySelector('[data-map-status]');
        var mode = panel.dataset.mapMode === 'players'
            ? 'players'
            : panel.dataset.mapMode === 'tournaments'
                ? 'tournaments'
                : 'requests';
        var apiKey = panel.dataset.mapApiKey;
        var url = panel.dataset.mapUrl;
        var placeholder = panel.dataset.mapAvatarPlaceholder || '';
        var viewerLat = parseFloat(panel.dataset.mapViewerLat || '');
        var viewerLng = parseFloat(panel.dataset.mapViewerLng || '');
        var hasViewer = Number.isFinite(viewerLat) && Number.isFinite(viewerLng);

        if (!canvas || !apiKey || !url) {
            if (status) {
                status.textContent = 'Карта недоступна: не настроен ключ Яндекс.Карт.';
            }
            return;
        }

        function setStatus(text, isError) {
            if (!status) {
                return;
            }
            status.textContent = text;
            status.hidden = !text;
            status.classList.toggle('is-error', Boolean(isError));
        }

        setStatus('Загружаем карту…', false);

        loadYmaps(apiKey)
            .then(function (ymaps) {
                return fetch(url, {headers: {'X-Requested-With': 'XMLHttpRequest'}})
                    .then(function (response) {
                        if (!response.ok) {
                            throw new Error('map data request failed');
                        }
                        return response.json();
                    })
                    .then(function (data) {
                        return {ymaps: ymaps, cities: Array.isArray(data) ? data : []};
                    });
            })
            .then(function (result) {
                render(panel, canvas, mode, result.ymaps, result.cities, {
                    placeholder: placeholder,
                    hasViewer: hasViewer,
                    viewerLat: viewerLat,
                    viewerLng: viewerLng,
                    setStatus: setStatus,
                });
            })
            .catch(function () {
                setStatus('Не удалось загрузить карту. Попробуйте обновить страницу.', true);
            });
    }

    function render(panel, canvas, mode, ymaps, cities, options) {
        if (!cities.length) {
            options.setStatus(
                mode === 'players'
                    ? 'Пока нет игроков с указанным городом.'
                    : mode === 'tournaments'
                        ? 'Турниров с указанным городом пока нет.'
                        : 'Активных заявок с указанным городом пока нет.',
                false
            );
            return;
        }

        buildStats(panel, cities, mode);
        options.setStatus('', false);

        var map = new ymaps.Map(canvas, {
            center: options.hasViewer ? [options.viewerLat, options.viewerLng] : [61.5, 105.3],
            zoom: options.hasViewer ? 10 : 3.5,
            controls: ['zoomControl', 'fullscreenControl'],
        });
        map.behaviors.disable('scrollZoom');

        var localPlacemark = null;
        var otherPlacemarks = [];
        var localCity = null;

        cities.forEach(function (city) {
            var isLocal = mode === 'players' && city.is_local;
            var balloon = mode === 'players'
                ? playerBalloon(city, options.placeholder)
                : mode === 'tournaments'
                    ? tournamentBalloon(city)
                    : requestBalloon(city);
            var count = mode === 'players'
                ? city.players_total
                : mode === 'tournaments'
                    ? city.tournaments_total
                    : city.requests_total;
            var placemark = new ymaps.Placemark(
                [city.lat, city.lng],
                {
                    balloonContent: balloon,
                    iconContent: String(count || 0),
                },
                {
                    iconLayout: 'default#imageWithContent',
                    iconImageHref: markerUrl(),
                    iconImageSize: [52, 52],
                    iconImageOffset: [-26, -26],
                    iconContentOffset: [0, 0],
                    iconContentLayout: ymaps.templateLayoutFactory.createClass(
                        '<div style="width:52px;height:52px;display:flex;align-items:center;justify-content:center;color:#fff;font-weight:700;font-size:16px;line-height:1;">$[properties.iconContent]</div>'
                    ),
                    hideIconOnBalloonOpen: false,
                    zIndex: isLocal ? 1200 : 900,
                }
            );
            if (isLocal) {
                localPlacemark = placemark;
                localCity = city;
            } else {
                otherPlacemarks.push(placemark);
            }
            map.geoObjects.add(placemark);
        });

        function fitAll() {
            if (!map.geoObjects.getBounds()) {
                return;
            }
            map.setBounds(map.geoObjects.getBounds(), {
                checkZoomRange: true,
                zoomMargin: [40, 40, 40, 40],
                duration: 250,
            });
        }

        function showLocal() {
            if (!localPlacemark) {
                fitAll();
                return;
            }
            focusLocal = true;
            setOthersVisible(false);
            map.setCenter([localCity.lat, localCity.lng], 10, {duration: 250});
            localPlacemark.balloon.open();
        }

        function showAll() {
            focusLocal = false;
            setOthersVisible(true);
            fitAll();
        }

        var othersVisible = true;
        var focusLocal = mode === 'players' && options.hasViewer && Boolean(localPlacemark);

        function setOthersVisible(visible) {
            if (othersVisible === visible) {
                return;
            }
            othersVisible = visible;
            otherPlacemarks.forEach(function (placemark) {
                if (visible) {
                    map.geoObjects.add(placemark);
                } else {
                    map.geoObjects.remove(placemark);
                }
            });
        }

        if (focusLocal) {
            setOthersVisible(false);
            map.events.add('boundschange', function (event) {
                var zoom = event.get('newZoom');
                if (zoom <= ALL_CITIES_ZOOM) {
                    focusLocal = false;
                    setOthersVisible(true);
                    return;
                }
                if (focusLocal) {
                    setOthersVisible(false);
                }
            });

            var toolbar = createToolbar(panel);
            if (toolbar) {
                toolbar.querySelector('[data-map-action="local"]').addEventListener('click', showLocal);
                toolbar.querySelector('[data-map-action="all"]').addEventListener('click', showAll);
            }
            window.setTimeout(function () {
                localPlacemark.balloon.open();
            }, 350);
        } else if (mode === 'players') {
            fitAll();
        } else {
            if (cities.length === 1) {
                map.setCenter([cities[0].lat, cities[0].lng], 9, {duration: 250});
            } else {
                fitAll();
            }
        }

        window.addEventListener('resize', function () {
            if (map && map.container) {
                map.container.fitToViewport();
            }
        });
    }

    panels.forEach(function (panel) {
        panel.addEventListener('toggle', function () {
            if (panel.open) {
                initPanel(panel);
            }
        });
        if (panel.open) {
            initPanel(panel);
        }
    });
})();
