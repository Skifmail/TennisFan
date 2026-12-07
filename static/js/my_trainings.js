// @ts-check
/** Интерактивная фильтрация заявок и быстрое обновление статусов в кабинете тренера. */
(function () {
    'use strict';

    const root = document.querySelector('.my-trainings');
    if (!root) return;

    root.querySelectorAll('.card').forEach(card => {
        if (card instanceof HTMLElement) {
            card.style.removeProperty('will-change');
        }
    });

    const toolbar = root.querySelector('[data-enrollment-toolbar]');
    const filterButtons = Array.from(root.querySelectorAll('[data-enrollment-filter]'));
    const liveStatus = root.querySelector('[data-status-live]');
    let activeFilter = 'all';

    if (toolbar instanceof HTMLElement) {
        toolbar.hidden = false;
    }

    /** Закрывает все открытые меню статуса, кроме опционального исключения. */
    function closeAllStatusMenus(exceptMenu) {
        root.querySelectorAll('details[data-status-menu][open]').forEach(menu => {
            if (menu !== exceptMenu) {
                menu.removeAttribute('open');
                delete menu.dataset.placement;
                delete menu.dataset.align;
            }
        });
    }

    /** Корректирует положение десктопного поповера у границ окна, чтобы он не обрезался. */
    function positionDesktopPopover(menu) {
        if (!(menu instanceof HTMLDetailsElement) || !menu.open) return;
        delete menu.dataset.placement;
        delete menu.dataset.align;
        if (window.matchMedia('(width <= 768px)').matches) return;

        const popover = menu.querySelector('.my-trainings-status-menu__popover');
        if (!(popover instanceof HTMLElement)) return;

        const rect = popover.getBoundingClientRect();
        if (rect.left < 12) {
            menu.dataset.align = 'left';
        }
        if (rect.bottom > window.innerHeight - 16 && rect.top > rect.height + 56) {
            menu.dataset.placement = 'top';
        }
    }

    root.querySelectorAll('details[data-status-menu]').forEach(menu => {
        if (!(menu instanceof HTMLDetailsElement)) return;
        menu.addEventListener('toggle', () => {
            if (menu.open) {
                closeAllStatusMenus(menu);
                positionDesktopPopover(menu);
            } else {
                delete menu.dataset.placement;
                delete menu.dataset.align;
            }
        });
    });

    root.querySelectorAll('[data-status-menu-close]').forEach(closeEl => {
        closeEl.addEventListener('click', event => {
            event.preventDefault();
            event.stopPropagation();
            const menu = closeEl.closest('details[data-status-menu]');
            if (menu instanceof HTMLDetailsElement) {
                menu.removeAttribute('open');
            }
        });
    });

    /** Пересчитывает счётчики KPI и сегментов по текущему состоянию карточек в DOM. */
    function refreshCounts() {
        const cards = Array.from(root.querySelectorAll('[data-enrollment-card]'));
        const counts = { all: cards.length, pending: 0, active: 0, archive: 0 };

        cards.forEach(card => {
            if (!(card instanceof HTMLElement)) return;
            const group = card.dataset.enrollmentGroup || 'pending';
            if (group === 'pending') counts.pending += 1;
            else if (group === 'active') counts.active += 1;
            else counts.archive += 1;
        });

        Object.entries(counts).forEach(([key, value]) => {
            root.querySelectorAll(`[data-kpi-count="${key}"], [data-filter-badge="${key}"]`).forEach(el => {
                el.textContent = String(value);
            });
        });

        const pendingKpi = root.querySelector('[data-kpi-count="pending"]');
        const kpiBox = pendingKpi ? pendingKpi.closest('.my-trainings-kpi') : null;
        if (kpiBox) {
            kpiBox.classList.toggle('my-trainings-kpi--attention', counts.pending > 0);
        }
    }

    /** Применяет фильтр по группе статуса ко всем спискам заявок. */
    function applyFilter(nextFilter) {
        activeFilter = nextFilter;
        closeAllStatusMenus(null);
        filterButtons.forEach(btn => {
            if (!(btn instanceof HTMLButtonElement)) return;
            const isSelected = btn.dataset.enrollmentFilter === activeFilter;
            btn.classList.toggle('is-active', isSelected);
            btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
        });

        root.querySelectorAll('[data-enrollment-container]').forEach(container => {
            let visibleCount = 0;
            container.querySelectorAll('[data-enrollment-card]').forEach(card => {
                if (!(card instanceof HTMLElement)) return;
                const matches = activeFilter === 'all' || card.dataset.enrollmentGroup === activeFilter;
                card.hidden = !matches;
                if (matches) visibleCount += 1;
            });
            const emptyHint = container.querySelector('[data-filter-empty]');
            if (emptyHint instanceof HTMLElement) {
                emptyHint.hidden = visibleCount > 0;
            }
        });
    }

    filterButtons.forEach(btn => {
        btn.addEventListener('click', () => {
            if (!(btn instanceof HTMLButtonElement)) return;
            applyFilter(btn.dataset.enrollmentFilter || 'all');
        });
    });

    /** Закрывает открытые меню статуса при клике вне них или по Escape. */
    document.addEventListener('click', event => {
        const target = event.target;
        if (!(target instanceof Node)) return;
        root.querySelectorAll('details[data-status-menu][open]').forEach(menu => {
            if (!menu.contains(target)) {
                menu.removeAttribute('open');
            }
        });
    });

    document.addEventListener('keydown', event => {
        if (event.key !== 'Escape') return;
        closeAllStatusMenus(null);
    });

    /** Обновляет карточку заявки без перезагрузки страницы при смене статуса. */
    root.querySelectorAll('form[data-status-form]').forEach(form => {
        if (!(form instanceof HTMLFormElement)) return;
        form.addEventListener('submit', async event => {
            if (!window.fetch) return;
            event.preventDefault();

            const card = form.closest('[data-enrollment-card]');
            if (!(card instanceof HTMLElement)) {
                form.submit();
                return;
            }

            const submitBtn = form.querySelector('button[type="submit"]');
            if (submitBtn instanceof HTMLButtonElement) {
                submitBtn.disabled = true;
            }

            try {
                const response = await fetch(form.action, {
                    method: 'POST',
                    body: new FormData(form),
                    headers: { 'X-Requested-With': 'XMLHttpRequest' },
                    credentials: 'same-origin',
                });
                if (!response.ok) {
                    form.submit();
                    return;
                }
                const payload = await response.json();
                if (!payload || !payload.ok) {
                    form.submit();
                    return;
                }

                const prevStatus = card.dataset.enrollmentStatus || '';
                if (prevStatus) {
                    card.classList.remove(`my-trainings-enrollment--${prevStatus}`);
                }
                card.dataset.enrollmentStatus = payload.status;
                card.dataset.enrollmentGroup = payload.filter_group;
                card.classList.add(`my-trainings-enrollment--${payload.status}`);

                const badge = card.querySelector('[data-enrollment-status-badge]');
                if (badge instanceof HTMLElement) {
                    if (prevStatus) {
                        badge.classList.remove(`my-trainings-enrollment__status--${prevStatus}`);
                    }
                    badge.classList.add(`my-trainings-enrollment__status--${payload.status}`);
                    badge.textContent = payload.status_display;
                }

                const contactedCell = card.querySelector('[data-contacted-value]');
                if (contactedCell instanceof HTMLElement) {
                    contactedCell.textContent = '';
                    if (payload.contacted_at_display) {
                        const timeEl = document.createElement('time');
                        timeEl.dateTime = payload.contacted_at_iso;
                        timeEl.textContent = payload.contacted_at_display;
                        contactedCell.appendChild(timeEl);
                    } else if (payload.status === 'cancelled') {
                        const span = document.createElement('span');
                        span.className = 'my-trainings-enrollment__fact-muted';
                        span.textContent = 'Отменена без связи';
                        contactedCell.appendChild(span);
                    } else {
                        const span = document.createElement('span');
                        span.className = 'my-trainings-enrollment__fact-pending';
                        span.textContent = 'Ожидает ответа';
                        contactedCell.appendChild(span);
                    }
                }

                const quickForm = card.querySelector('.my-trainings-status-quick');
                if (quickForm instanceof HTMLElement) {
                    quickForm.hidden = payload.status !== 'pending';
                }

                card.querySelectorAll('[data-status-option]').forEach(opt => {
                    if (!(opt instanceof HTMLElement)) return;
                    opt.classList.toggle('is-current', opt.dataset.statusOption === payload.status);
                });

                closeAllStatusMenus(null);
                refreshCounts();
                applyFilter(activeFilter);

                if (liveStatus instanceof HTMLElement) {
                    const id = card.dataset.enrollmentId || '';
                    liveStatus.textContent = `Заявка №${id}: статус «${payload.status_display}» сохранён.`;
                }
            } catch (_err) {
                form.submit();
            } finally {
                if (submitBtn instanceof HTMLButtonElement) {
                    submitBtn.disabled = false;
                }
            }
        });
    });
})();
