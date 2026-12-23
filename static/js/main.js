/**
 * TennisFan - Main JavaScript
 */

/**
 * Набирает числа в метриках героя главной от нуля до значения data-count-to.
 */
function initHeroMetricCounters() {
    var nodes = document.querySelectorAll('.hero-metric__value[data-count-to]');
    if (!nodes.length) {
        return;
    }
    var reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var duration = 1400;

    nodes.forEach(function(el) {
        var target = parseInt(el.getAttribute('data-count-to'), 10);
        if (!isFinite(target) || target < 0) {
            return;
        }
        if (reduceMotion) {
            el.textContent = String(target);
            return;
        }
        var start = null;
        el.textContent = '0';

        function frame(ts) {
            if (start === null) {
                start = ts;
            }
            var progress = Math.min(1, (ts - start) / duration);
            var eased = 1 - Math.pow(1 - progress, 3);
            el.textContent = String(Math.round(target * eased));
            if (progress < 1) {
                window.requestAnimationFrame(frame);
            } else {
                el.textContent = String(target);
            }
        }

        window.requestAnimationFrame(frame);
    });
}

/**
 * Переводит фокус между полями счёта в пределах текущего матча:
 * автоматически после ввода, а также вручную по Backspace и стрелкам ← / →.
 */
function initMatchScoreNavigation() {
    document.querySelectorAll('input[data-score-order]').forEach(function (field) {
        if (!field.form) return;
        const order = Number(field.dataset.scoreOrder);
        const prev = field.form.querySelector('[data-score-order="' + (order - 1) + '"]');
        const next = field.form.querySelector('[data-score-order="' + (order + 1) + '"]');
        if (!prev && !next) return;

        let timer;
        function focusField(target) {
            if (!target || target.disabled) return;
            clearTimeout(timer);
            target.focus();
            target.select();
        }
        function advance() {
            if (document.activeElement !== field || !next || next.disabled) return;
            focusField(next);
        }

        field.addEventListener('blur', function () {
            clearTimeout(timer);
        });
        field.addEventListener('keydown', function (event) {
            if (event.ctrlKey || event.metaKey || event.altKey) return;
            if (event.key === 'Backspace' && field.value === '' && prev) {
                event.preventDefault();
                focusField(prev);
            } else if (event.key === 'ArrowLeft' && prev) {
                event.preventDefault();
                focusField(prev);
            } else if (event.key === 'ArrowRight' && next) {
                event.preventDefault();
                focusField(next);
            }
        });
        field.addEventListener('input', function (event) {
            clearTimeout(timer);
            if (!next || event.isComposing || event.inputType?.startsWith('delete') ||
                !/^\d+$/.test(field.value) || !field.validity.valid) return;

            // Даём дописать двузначный счёт тай-брейка.
            const canContinue = field.max
                ? Number(field.value) * 10 <= Number(field.max)
                : order === 5 || field.value === '1' || field.value === '2';
            if (/^[1-9]$/.test(field.value) && canContinue) {
                timer = setTimeout(advance, 850);
            } else {
                advance();
            }
        });
    });
}

document.addEventListener('DOMContentLoaded', function() {
    initMatchScoreNavigation();
    initHeroMetricCounters();

    // Mobile navigation toggle
    const navToggle = document.getElementById('nav-toggle');
    const navMenuMobile = document.getElementById('nav-menu-mobile');

    if (navToggle && navMenuMobile) {
        navToggle.addEventListener('click', function(e) {
            e.stopPropagation();
            navMenuMobile.classList.toggle('active');
            navToggle.classList.toggle('active');
        });

        document.addEventListener('click', function(e) {
            if (!navToggle.contains(e.target) && !navMenuMobile.contains(e.target)) {
                navMenuMobile.classList.remove('active');
                navToggle.classList.remove('active');
            }
        });

        navMenuMobile.querySelectorAll('.nav-menu-link').forEach(function(link) {
            link.addEventListener('click', function() {
                navMenuMobile.classList.remove('active');
                navToggle.classList.remove('active');
            });
        });
    }

    // User dropdown toggle (desktop hover + mobile click via .open)
    function setupUserDropdown(toggleId, dropdownId) {
        const userMenuToggle = document.getElementById(toggleId);
        const userDropdown = document.getElementById(dropdownId);
        if (!userMenuToggle || !userDropdown) return;
        const dropdown = userMenuToggle.closest('.nav-dropdown');
        if (!dropdown) return;
        userMenuToggle.addEventListener('click', function(e) {
            e.stopPropagation();
            e.preventDefault();
            const isOpen = dropdown.classList.contains('open');
            document.querySelectorAll('.nav-dropdown').forEach(function(d) {
                d.classList.remove('open');
            });
            if (!isOpen) {
                dropdown.classList.add('open');
            } else {
                userMenuToggle.blur();
            }
        });
        document.addEventListener('click', function(e) {
            if (!dropdown.contains(e.target)) {
                dropdown.classList.remove('open');
            }
        });
    }
    setupUserDropdown('user-menu-toggle', 'user-dropdown');
    setupUserDropdown('club-user-menu-toggle', 'club-user-dropdown');

    // Десктоп: пункты, которые не влезают в одну строку, уходят в «Ещё».
    function setupDesktopNavOverflow() {
        var menu = document.getElementById('nav-menu-desktop');
        var track = document.getElementById('nav-menu-track');
        var more = document.getElementById('nav-more');
        var toggle = document.getElementById('nav-more-toggle');
        var panel = document.getElementById('nav-more-panel');
        if (!menu || !track || !more || !toggle || !panel) return;

        var desktopQuery = window.matchMedia('(min-width: 1025px)');
        var links = Array.prototype.slice.call(track.querySelectorAll('.nav-menu-desktop__link'));
        links.forEach(function(link, index) {
            link.dataset.navIndex = String(index);
        });

        function orderedLinks() {
            return links.slice().sort(function(a, b) {
                return Number(a.dataset.navIndex) - Number(b.dataset.navIndex);
            });
        }

        function closeMore() {
            more.classList.remove('is-open');
            toggle.setAttribute('aria-expanded', 'false');
        }

        function trackOverflows() {
            var child = track.firstElementChild;
            if (!child) return false;
            var box = track.getBoundingClientRect();
            var item = child.getBoundingClientRect();
            return item.left < box.left - 0.5;
        }

        function layout() {
            orderedLinks().forEach(function(link) {
                track.appendChild(link);
            });
            more.hidden = true;
            closeMore();
            if (!desktopQuery.matches) return;
            if (!trackOverflows()) return;

            more.hidden = false;
            var guard = 0;
            while (trackOverflows() && track.lastElementChild && guard < 40) {
                panel.insertBefore(track.lastElementChild, panel.firstChild);
                guard += 1;
            }
        }

        var frame = 0;
        function schedule() {
            if (frame) window.cancelAnimationFrame(frame);
            frame = window.requestAnimationFrame(function() {
                frame = 0;
                layout();
            });
        }

        toggle.addEventListener('click', function(event) {
            event.stopPropagation();
            event.preventDefault();
            var willOpen = !more.classList.contains('is-open');
            closeMore();
            if (willOpen) {
                more.classList.add('is-open');
                toggle.setAttribute('aria-expanded', 'true');
            }
        });
        document.addEventListener('click', function(event) {
            if (!more.contains(event.target)) closeMore();
        });
        document.addEventListener('keydown', function(event) {
            if (event.key === 'Escape') closeMore();
        });
        window.addEventListener('resize', schedule);
        if (typeof desktopQuery.addEventListener === 'function') {
            desktopQuery.addEventListener('change', schedule);
        }
        if (document.fonts && document.fonts.ready) {
            document.fonts.ready.then(schedule);
        }
        schedule();
    }
    setupDesktopNavOverflow();

    // Auto-hide alerts after 5 seconds
    document.querySelectorAll('.alert').forEach(function(el) {
        if (el.dataset.persistMessages === 'true') {
            return;
        }
        var messagesContainer = el.closest('.messages-container');
        if (messagesContainer && messagesContainer.dataset.persistMessages === 'true') {
            return;
        }
        setTimeout(function() {
            el.style.transition = 'opacity 0.3s ease';
            el.style.opacity = '0';
            el.addEventListener('transitionend', function() {
                el.remove();
            }, { once: true });
        }, 5000);
    });

    // Smooth scroll for in-page anchor links.
    // Ссылку проверяем в момент клика: модалки подменяют href="#" на внешний
    // адрес мессенджера, и перехватывать такой переход нельзя.
    document.querySelectorAll('a[href^="#"]').forEach(function(anchor) {
        anchor.addEventListener('click', function(e) {
            const href = this.getAttribute('href') || '';
            if (href.length < 2 || href.charAt(0) !== '#') return;
            const target = document.querySelector(href);
            if (!target) return;
            e.preventDefault();
            target.scrollIntoView({ behavior: 'smooth', block: 'start' });
        });
    });

    // Звонок запускается только после системного подтверждения; Enter работает так же, как клик.
    document.addEventListener('click', function(event) {
        if (event.defaultPrevented || !(event.target instanceof Element)) return;
        const contact = event.target.closest('a.sparring-contact[data-confirm-call]');
        if (contact && !window.confirm('Позвонить?')) event.preventDefault();
    });

    // Нативный фокус может оставить вкладку частично за краем прокручиваемого ряда.
    // Показываем её целиком сразу, без анимации и изменения порядка Tab.
    document.querySelectorAll('.sparring-tabs').forEach(function(tabs) {
        tabs.addEventListener('focusin', function(event) {
            const tab = event.target.closest('.sparring-tab');
            if (!tab || tabs.scrollWidth <= tabs.clientWidth) return;
            tab.scrollIntoView({ behavior: 'instant', block: 'nearest', inline: 'nearest' });
        });
    });

    // Карточки: появление снизу вверх по очереди слева направо (кроме рабочего кабинета .my-trainings,
    // где карточки содержат выпадающие меню/bottom-sheet и не должны получать will-change: transform)
    var cards = document.querySelectorAll('.main .card:not(.my-trainings .card), .main .match-card');
    var staggerMs = 100;
    var pendingReveal = false;

    function sortByPosition(nodes) {
        var arr = Array.prototype.slice.call(nodes);
        var rects = new Map();
        arr.forEach(function(el) { rects.set(el, el.getBoundingClientRect()); });
        return arr.sort(function(a, b) {
            var ra = rects.get(a), rb = rects.get(b);
            var rowA = Math.round(ra.top / 30), rowB = Math.round(rb.top / 30);
            if (rowA !== rowB) return rowA - rowB;
            return ra.left - rb.left;
        });
    }

    function revealBatch() {
        pendingReveal = false;
        var winH = window.innerHeight;
        var toReveal = [];
        cards.forEach(function(card) {
            if (card.classList.contains('card-in-view')) return;
            var r = card.getBoundingClientRect();
            if (r.top < winH + 60) toReveal.push(card);
        });
        if (toReveal.length === 0) return;
        toReveal = sortByPosition(toReveal);
        toReveal.forEach(function(card, i) {
            card.style.transitionDelay = (i * staggerMs) / 1000 + 's';
            card.classList.add('card-in-view');
            if (observer) observer.unobserve(card);
            card.addEventListener('transitionend', function onEnd() {
                card.removeEventListener('transitionend', onEnd);
                card.style.willChange = 'auto';
            }, { once: true });
        });
    }

    var observer = null;
    if (cards.length && 'IntersectionObserver' in window) {
        observer = new IntersectionObserver(function(entries) {
            var hasNew = entries.some(function(e) { return e.isIntersecting; });
            if (hasNew && !pendingReveal) {
                pendingReveal = true;
                requestAnimationFrame(revealBatch);
            }
        }, { rootMargin: '0px 0px -40px 0px', threshold: 0.01 });
        cards.forEach(function(card) {
            card.style.willChange = 'transform, opacity';
            observer.observe(card);
        });
        requestAnimationFrame(revealBatch);
    } else {
        cards.forEach(function(card) {
            card.classList.add('card-in-view');
        });
    }

    // Footer accordion: на desktop открыт только один раздел, на mobile поведение прежнее
    var footerSections = Array.from(document.querySelectorAll('.footer-section'));
    function isDesktopFooter() {
        return window.matchMedia('(min-width: 769px)').matches;
    }
    function setFooterSectionState(section, isOpen) {
        var sectionBtn = section.querySelector('[data-footer-toggle]');
        section.classList.toggle('is-open', isOpen);
        if (sectionBtn) sectionBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    }
    function initDesktopFooterState() {
        if (!footerSections.length) return;
        if (isDesktopFooter()) {
            footerSections.forEach(function(section) {
                setFooterSectionState(section, false);
            });
            return;
        }
        footerSections.forEach(function(section) {
            setFooterSectionState(section, false);
        });
    }
    footerSections.forEach(function(section) {
        var btn = section.querySelector('[data-footer-toggle]');
        if (!btn) return;
        btn.addEventListener('click', function(e) {
            e.preventDefault();
            var willOpen = !section.classList.contains('is-open');
            if (isDesktopFooter()) {
                footerSections.forEach(function(otherSection) {
                    setFooterSectionState(otherSection, false);
                });
                if (willOpen) {
                    setFooterSectionState(section, true);
                }
                syncFooterAnim();
                return;
            }
            var isOpen = section.classList.toggle('is-open');
            btn.setAttribute('aria-expanded', isOpen === true ? 'true' : 'false');
            syncFooterAnim();
        });
    });
    initDesktopFooterState();
    window.addEventListener('resize', initDesktopFooterState);

    var footerAnim = document.querySelector('.footer-anim');
    var footerAnimVideo = footerAnim ? footerAnim.querySelector('video') : null;
    var footerAnimWide = window.matchMedia('(min-width: 1201px)');
    var footerAnimReduced = window.matchMedia('(prefers-reduced-motion: reduce)');

    function footerAnimShouldPlay() {
        if (!footerAnim || !footerAnimVideo) return false;
        if (!footerAnimWide.matches || footerAnimReduced.matches) return false;
        return !footerSections.some(function(section) {
            return section.classList.contains('is-open');
        });
    }

    function syncFooterAnim() {
        if (!footerAnim || !footerAnimVideo) return;
        var play = footerAnimShouldPlay();
        footerAnim.classList.toggle('is-hidden', !play);
        if (!play) {
            footerAnimVideo.pause();
            return;
        }
        if (!footerAnimVideo.getAttribute('data-footer-loaded')) {
            var src = footerAnimVideo.getAttribute('data-footer-src');
            if (!src) return;
            var source = document.createElement('source');
            source.src = src;
            source.type = footerAnimVideo.getAttribute('data-footer-type') || 'video/mp4';
            footerAnimVideo.appendChild(source);
            footerAnimVideo.setAttribute('data-footer-loaded', '1');
            footerAnimVideo.load();
        }
        var playPromise = footerAnimVideo.play();
        if (playPromise && playPromise.catch) {
            playPromise.catch(function() {});
        }
    }

    if (footerAnim && window.IntersectionObserver) {
        var footerAnimObserver = new IntersectionObserver(function(entries) {
            if (!entries.some(function(entry) { return entry.isIntersecting; })) return;
            syncFooterAnim();
            footerAnimObserver.disconnect();
        }, { rootMargin: '160px' });
        footerAnimObserver.observe(footerAnim);
    } else {
        syncFooterAnim();
    }
    footerAnimWide.addEventListener('change', syncFooterAnim);
    window.addEventListener('resize', syncFooterAnim);

    // Кастомный file picker: русские подписи + имя выбранного файла
    document.querySelectorAll('[data-file-picker], .club-invites-file-picker').forEach(function(picker) {
        var input = picker.querySelector('input[type="file"]');
        var nameEl = picker.querySelector('[data-file-name]');
        if (!input || !nameEl) return;
        var fallbackName = nameEl.textContent || 'Файл не выбран';
        input.addEventListener('change', function() {
            var fileName = (input.files && input.files.length > 0) ? input.files[0].name : '';
            nameEl.textContent = fileName || fallbackName;
            nameEl.title = fileName || '';
        });
    });

    // Home tournaments: AJAX фильтры и пагинация
    var tournamentsForm = document.getElementById('home-tournaments-filter');
    var tournamentsBlock = document.getElementById('home-tournaments-block');
    var tournamentsSection = document.querySelector('.section-tournaments-spaced');

    if (tournamentsForm && tournamentsBlock) {
        var baseUrl = tournamentsForm.getAttribute('action') || window.location.pathname;

        function revealHomeTournamentCards() {
            tournamentsBlock.querySelectorAll('.card, .match-card').forEach(function(card) {
                card.classList.add('card-in-view');
                card.style.willChange = 'auto';
                card.style.transitionDelay = '0s';
            });
        }

        function attachPaginationHandlers() {
            tournamentsBlock.querySelectorAll('[data-page-link="home-tournaments"]').forEach(function(link) {
                link.addEventListener('click', function(e) {
                    e.preventDefault();
                    var url = new URL(this.href, window.location.origin);
                    url.searchParams.set('partial', 'tournaments');
                    loadTournaments(url.toString(), true);
                });
            });
        }

        function updateUrlWithoutPartial(fullUrl) {
            try {
                var url = new URL(fullUrl, window.location.origin);
                url.searchParams.delete('partial');
                history.pushState({ homeTournaments: true }, '', url.pathname + (url.search ? url.search : ''));
            } catch (e) {
                // ignore
            }
        }

        function scrollToTournaments() {
            var target = tournamentsSection || tournamentsBlock;
            if (!target) return;
            target.scrollIntoView({ behavior: 'smooth', block: 'start' });
        }

        function collapseHomeFiltersDrawer() {
            var drawer = tournamentsForm.querySelector('.tournaments-filters__drawer-check');
            if (drawer) {
                drawer.checked = false;
            }
        }

        function homeFilterChipLabels() {
            var chips = [];
            var cityInput = tournamentsForm.querySelector('[name="city"]');
            if (cityInput && cityInput.value.trim()) {
                chips.push(cityInput.value.trim());
            }
            ['category', 'gender', 'duration', 'club'].forEach(function(name) {
                var input = tournamentsForm.querySelector('[name="' + name + '"]');
                if (!input || !String(input.value || '').trim()) {
                    return;
                }
                var wrap = input.closest('[data-filter-select], [data-club-filter]');
                var current = wrap && wrap.querySelector('.club-filter-select__current');
                var label = current ? current.textContent.replace(/\s+/g, ' ').trim() : input.value;
                if (label) {
                    chips.push(label);
                }
            });
            return chips;
        }

        function syncHomeFilterChips() {
            var chips = homeFilterChipLabels();
            var toolbar = tournamentsForm.querySelector('.tournaments-filters__toolbar');
            var toggleCopy = toolbar && toolbar.querySelector('.tournaments-filters__toggle-copy');
            var countEl = toggleCopy && toggleCopy.querySelector('.tournaments-filters__count');
            var meta = toolbar && toolbar.querySelector('.tournaments-filters__meta');

            tournamentsForm.classList.toggle('tournaments-filters--has-active', chips.length > 0);

            if (toggleCopy) {
                if (chips.length) {
                    if (!countEl) {
                        countEl = document.createElement('span');
                        countEl.className = 'tournaments-filters__count';
                        toggleCopy.appendChild(countEl);
                    }
                    countEl.textContent = String(chips.length);
                } else if (countEl) {
                    countEl.remove();
                }
            }

            if (!chips.length) {
                if (meta) {
                    meta.remove();
                }
                return;
            }

            if (!meta && toolbar) {
                meta = document.createElement('div');
                meta.className = 'tournaments-filters__meta';
                meta.innerHTML =
                    '<ul class="tournaments-filters__chips" aria-label="Выбранные фильтры"></ul>' +
                    '<a class="tournaments-filters__reset" href="?" data-home-tournaments-reset="1">Сбросить</a>';
                toolbar.appendChild(meta);
            }

            var list = meta && meta.querySelector('.tournaments-filters__chips');
            if (!list) {
                return;
            }
            list.innerHTML = '';
            chips.forEach(function(chip) {
                var item = document.createElement('li');
                item.className = 'tournaments-filters__chip';
                item.textContent = chip;
                list.appendChild(item);
            });
        }

        function setHomeFilterFieldActive(field, isActive) {
            if (!field) {
                return;
            }
            field.classList.toggle('is-active', Boolean(isActive));
        }

        function syncHomeFilterActiveFields() {
            var cityInput = tournamentsForm.querySelector('[name="city"]');
            setHomeFilterFieldActive(
                cityInput && cityInput.closest('.tournaments-filters__field'),
                cityInput && cityInput.value.trim()
            );
            ['category', 'gender', 'duration', 'club'].forEach(function(name) {
                var input = tournamentsForm.querySelector('[name="' + name + '"]');
                setHomeFilterFieldActive(
                    input && input.closest('.tournaments-filters__field'),
                    input && String(input.value || '').trim()
                );
            });
        }

        function resetHomeFilterSelect(wrap, emptyLabel) {
            if (!wrap) {
                return;
            }
            var hidden = wrap.querySelector('input[type="hidden"]');
            var current = wrap.querySelector('.club-filter-select__current');
            if (hidden) {
                hidden.value = '';
            }
            if (current) {
                current.textContent = emptyLabel;
            }
            wrap.querySelectorAll('.club-filter-select__option').forEach(function(option) {
                var isEmpty = option.getAttribute('data-value') === '';
                option.classList.toggle('is-selected', isEmpty);
                option.setAttribute('aria-selected', isEmpty ? 'true' : 'false');
            });
        }

        function clearHomeTournamentFilters() {
            var cityInput = tournamentsForm.querySelector('[name="city"]');
            if (cityInput) {
                cityInput.value = '';
            }
            tournamentsForm.querySelectorAll('[data-filter-select]').forEach(function(wrap) {
                resetHomeFilterSelect(wrap, 'Все');
            });
            resetHomeFilterSelect(
                tournamentsForm.querySelector('[data-club-filter]'),
                'Все турниры'
            );
            syncHomeFilterActiveFields();
            syncHomeFilterChips();
        }

        function loadTournaments(url, pushState) {
            tournamentsBlock.classList.add('is-loading');
            fetch(url, {
                headers: {
                    'X-Requested-With': 'XMLHttpRequest'
                }
            })
                .then(function(response) { return response.text(); })
                .then(function(html) {
                    tournamentsBlock.innerHTML = html;
                    tournamentsBlock.classList.remove('is-loading');
                    revealHomeTournamentCards();
                    if (pushState) {
                        updateUrlWithoutPartial(url);
                    }
                    attachPaginationHandlers();
                    collapseHomeFiltersDrawer();
                    syncHomeFilterActiveFields();
                    syncHomeFilterChips();
                    scrollToTournaments();
                })
                .catch(function() {
                    tournamentsBlock.classList.remove('is-loading');
                });
        }

        tournamentsForm.addEventListener('submit', function(e) {
            e.preventDefault();
            var formData = new FormData(tournamentsForm);
            var params = new URLSearchParams(formData);
            params.set('partial', 'tournaments');
            var url = baseUrl + '?' + params.toString();
            loadTournaments(url, true);
        });

        var resetRoot = tournamentsSection || tournamentsForm;
        resetRoot.addEventListener('click', function(e) {
            var resetLink = e.target.closest('[data-home-tournaments-reset="1"]');
            if (!resetLink) {
                return;
            }
            e.preventDefault();
            clearHomeTournamentFilters();
            var url = baseUrl + '?partial=tournaments';
            var sportInput = document.getElementById('home-filter-sport');
            if (sportInput && sportInput.value) {
                url += '&sport=' + encodeURIComponent(sportInput.value);
            }
            loadTournaments(url, true);
        });

        attachPaginationHandlers();

        document.addEventListener('home:tournaments-replaced', function() {
            revealHomeTournamentCards();
            attachPaginationHandlers();
            syncHomeFilterActiveFields();
            syncHomeFilterChips();
        });

        window.addEventListener('popstate', function() {
            if (document.getElementById('home-rating-block')) {
                return;
            }
            var url = new URL(window.location.href);
            url.searchParams.set('partial', 'tournaments');
            loadTournaments(url.toString(), false);
        });
    }

    // Club dashboard: bottom nav "Ещё" sheet (mobile)
    (function() {
        var bottomNav = document.querySelector('.club-bottom-nav');
        var sheet = document.getElementById('club-bottom-sheet');
        if (!bottomNav || !sheet) return;

        var moreBtn = bottomNav.querySelector('[data-club-bottom-more]');
        var backdrop = sheet.querySelector('[data-club-bottom-close]');

        function openSheet() {
            sheet.classList.add('is-open');
            sheet.setAttribute('aria-hidden', 'false');
        }

        function closeSheet() {
            sheet.classList.remove('is-open');
            sheet.setAttribute('aria-hidden', 'true');
        }

        if (moreBtn) {
            moreBtn.addEventListener('click', function(e) {
                e.preventDefault();
                openSheet();
            });
        }

        if (backdrop) {
            backdrop.addEventListener('click', function() {
                closeSheet();
            });
        }

        document.addEventListener('keydown', function(e) {
            if (e.key === 'Escape') {
                closeSheet();
            }
        });
    })();

    // Club dashboard: chart bars height from data-height (avoids template in style attrs)
    document.querySelectorAll('.club-dashboard-chart__bar[data-height]').forEach(function(el) {
        var raw = el.getAttribute('data-height') || '';
        var n = parseFloat(raw);
        if (Number.isFinite(n)) {
            el.style.height = n + '%';
        }
    });

    /* Фолбэк изображений (WebP → JPEG → оригинал) живёт в инлайн-обработчике
       в <head> шаблона base.html: здесь скрипт отложенный и быстрый ответ 403
       приходит раньше, чем этот обработчик успевает подписаться. */

    window.addEventListener('load', function() {
        if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
            return;
        }
        var start = function() {
            document.querySelectorAll('video[data-deferred-src]').forEach(function(video) {
                if (video.getAttribute('data-deferred-loaded')) {
                    return;
                }
                var src = video.getAttribute('data-deferred-src');
                if (!src) {
                    return;
                }
                var source = document.createElement('source');
                source.src = src;
                source.type = 'video/mp4';
                video.appendChild(source);
                video.setAttribute('data-deferred-loaded', '1');
                video.autoplay = true;
                video.load();
                var wrapper = video.closest('.hero-video-wrapper');
                var reveal = function() {
                    if (wrapper) {
                        wrapper.classList.add('is-ready');
                    }
                };
                video.addEventListener('loadeddata', reveal, { once: true });
                video.addEventListener('canplay', reveal, { once: true });
                if (video.readyState >= 2) {
                    reveal();
                }
                var play = video.play();
                if (play && play.catch) {
                    play.catch(function() {});
                }
            });
        };
        if (window.requestIdleCallback) {
            window.requestIdleCallback(start, { timeout: 1500 });
        } else {
            window.setTimeout(start, 400);
        }
    });
});
