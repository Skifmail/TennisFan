/**
 * Простой лайтбокс: клик по фото открывает всплывающее окно с подписью, листанием
 * и торжественным музыкальным сопровождением на фотографиях победителей.
 *
 * Использование: ссылка с классом js-lightbox, атрибуты:
 * - data-lightbox-src
 * - data-lightbox-caption
 * - data-lightbox-group
 * - data-lightbox-winner="1" (опционально — включает победную музыку)
 */
(function () {
    'use strict';

    var scriptEl = document.currentScript || document.querySelector('script[data-winner-audio-src]');
    var winnerAudioSrc = scriptEl ? (scriptEl.getAttribute('data-winner-audio-src') || '') : '';

    var overlay = null;
    var imgEl = null;
    var captionEl = null;
    var counterEl = null;
    var soundBtn = null;
    var winnerPillEl = null;
    var currentGroup = [];
    var currentIndex = 0;
    var touchStartX = 0;
    var touchStartY = 0;
    var touchDeltaX = 0;
    var SWIPE_THRESHOLD = 50;

    var TARGET_VOLUME = 0.65;
    var FADE_STEP_MS = 40;
    var FADE_STEPS = 8;
    var winnerAudio = null;
    var fadeTimer = null;
    var isMuted = readMutedPreference();

    function readMutedPreference() {
        try {
            return window.sessionStorage.getItem('lightbox_winner_muted') === '1';
        } catch (err) {
            return false;
        }
    }

    function saveMutedPreference(muted) {
        try {
            if (muted) {
                window.sessionStorage.setItem('lightbox_winner_muted', '1');
            } else {
                window.sessionStorage.removeItem('lightbox_winner_muted');
            }
        } catch (err) {
            // Игнорируем ограничения приватного режима браузера
        }
    }

    function clearAudioFade() {
        if (fadeTimer !== null) {
            window.clearInterval(fadeTimer);
            fadeTimer = null;
        }
    }

    function getOrCreateAudio() {
        if (winnerAudio || !winnerAudioSrc) return winnerAudio;
        winnerAudio = new window.Audio(winnerAudioSrc);
        winnerAudio.loop = true;
        winnerAudio.preload = 'auto';
        winnerAudio.volume = TARGET_VOLUME;
        return winnerAudio;
    }

    function playWinnerMusic() {
        if (!winnerAudioSrc || isMuted) return;
        clearAudioFade();
        var audio = getOrCreateAudio();
        if (!audio) return;
        audio.volume = TARGET_VOLUME;
        if (!audio.paused) {
            return;
        }
        var playPromise = audio.play();
        if (playPromise && typeof playPromise.catch === 'function') {
            playPromise.catch(function () {});
        }
    }

    function stopWinnerMusic(immediate) {
        clearAudioFade();
        if (!winnerAudio) return;
        if (winnerAudio.paused) {
            winnerAudio.currentTime = 0;
            winnerAudio.volume = TARGET_VOLUME;
            return;
        }
        if (immediate) {
            winnerAudio.pause();
            winnerAudio.currentTime = 0;
            winnerAudio.volume = TARGET_VOLUME;
            return;
        }
        var stepVolume = winnerAudio.volume / FADE_STEPS;
        fadeTimer = window.setInterval(function () {
            if (!winnerAudio || winnerAudio.paused) {
                clearAudioFade();
                return;
            }
            var nextVol = winnerAudio.volume - stepVolume;
            if (nextVol <= 0.04) {
                clearAudioFade();
                winnerAudio.pause();
                winnerAudio.currentTime = 0;
                winnerAudio.volume = TARGET_VOLUME;
            } else {
                winnerAudio.volume = nextVol;
            }
        }, FADE_STEP_MS);
    }

    function updateSoundButtonUI() {
        if (!soundBtn) return;
        soundBtn.textContent = isMuted ? '🔇' : '🔊';
        soundBtn.classList.toggle('is-muted', isMuted);
        var label = isMuted ? 'Включить победную музыку' : 'Выключить победную музыку';
        soundBtn.setAttribute('aria-label', label);
        soundBtn.setAttribute('title', label);
        soundBtn.setAttribute('aria-pressed', isMuted ? 'true' : 'false');
    }

    function getOrCreateOverlay() {
        if (overlay) return overlay;
        overlay = document.createElement('div');
        overlay.className = 'lightbox-overlay';
        overlay.setAttribute('role', 'dialog');
        overlay.setAttribute('aria-modal', 'true');
        overlay.setAttribute('aria-label', 'Просмотр изображения');
        overlay.innerHTML =
            '<button type="button" class="lightbox-sound" aria-label="Выключить победную музыку" hidden>🔊</button>' +
            '<button type="button" class="lightbox-close" aria-label="Закрыть">&times;</button>' +
            '<button type="button" class="lightbox-prev" aria-label="Предыдущее">&lsaquo;</button>' +
            '<button type="button" class="lightbox-next" aria-label="Следующее">&rsaquo;</button>' +
            '<div class="lightbox-content">' +
            '  <div class="lightbox-winner-pill" hidden>🏆 Победители</div>' +
            '  <img src="" alt="" class="lightbox-img">' +
            '  <p class="lightbox-caption"></p>' +
            '  <p class="lightbox-counter" hidden></p>' +
            '</div>';
        imgEl = overlay.querySelector('.lightbox-img');
        captionEl = overlay.querySelector('.lightbox-caption');
        counterEl = overlay.querySelector('.lightbox-counter');
        soundBtn = overlay.querySelector('.lightbox-sound');
        winnerPillEl = overlay.querySelector('.lightbox-winner-pill');
        updateSoundButtonUI();

        soundBtn.addEventListener('click', function (e) {
            e.stopPropagation();
            isMuted = !isMuted;
            saveMutedPreference(isMuted);
            updateSoundButtonUI();
            var currentItem = currentGroup[currentIndex];
            if (isMuted) {
                stopWinnerMusic(true);
            } else if (currentItem && currentItem.isWinner) {
                playWinnerMusic();
            }
        });

        overlay.addEventListener('click', function (e) {
            if (e.target === overlay || e.target.classList.contains('lightbox-close')) {
                close();
            }
        });
        overlay.querySelector('.lightbox-prev').addEventListener('click', function (e) {
            e.stopPropagation();
            prev();
        });
        overlay.querySelector('.lightbox-next').addEventListener('click', function (e) {
            e.stopPropagation();
            next();
        });
        document.addEventListener('keydown', function (e) {
            if (!overlay.classList.contains('lightbox-open')) return;
            if (e.key === 'Escape') close();
            if (e.key === 'ArrowLeft') prev();
            if (e.key === 'ArrowRight') next();
        });

        // Свайп на мобильном: горизонтальный жест листает фото
        overlay.addEventListener('touchstart', onTouchStart, { passive: true });
        overlay.addEventListener('touchmove', onTouchMove, { passive: true });
        overlay.addEventListener('touchend', onTouchEnd, { passive: true });

        document.body.appendChild(overlay);
        return overlay;
    }

    function onTouchStart(e) {
        if (!e.touches || e.touches.length !== 1) return;
        touchStartX = e.touches[0].clientX;
        touchStartY = e.touches[0].clientY;
        touchDeltaX = 0;
    }

    function onTouchMove(e) {
        if (!e.touches || e.touches.length !== 1) return;
        touchDeltaX = e.touches[0].clientX - touchStartX;
    }

    function onTouchEnd(e) {
        if (currentGroup.length <= 1) return;
        var deltaY = e.changedTouches && e.changedTouches[0]
            ? e.changedTouches[0].clientY - touchStartY
            : 0;
        // Игнорируем вертикальный скролл: свайп должен быть заметно горизонтальным
        if (Math.abs(touchDeltaX) < SWIPE_THRESHOLD) return;
        if (Math.abs(touchDeltaX) < Math.abs(deltaY)) return;
        if (touchDeltaX < 0) {
            next();
        } else {
            prev();
        }
        touchDeltaX = 0;
    }

    function syncWinnerState(item) {
        var isWinner = Boolean(item && item.isWinner);
        if (overlay) {
            overlay.classList.toggle('lightbox-overlay--winner', isWinner);
        }
        if (winnerPillEl) {
            winnerPillEl.hidden = !isWinner;
        }
        if (soundBtn) {
            soundBtn.hidden = !(isWinner && winnerAudioSrc);
            updateSoundButtonUI();
        }
        if (isWinner) {
            playWinnerMusic();
        } else {
            stopWinnerMusic(false);
        }
    }

    function renderCurrent() {
        var item = currentGroup[currentIndex];
        if (!item || !imgEl) return;
        imgEl.src = item.src;
        imgEl.alt = item.caption || '';
        captionEl.textContent = item.caption || '';
        captionEl.style.display = item.caption ? '' : 'none';
        if (counterEl) {
            if (currentGroup.length > 1) {
                counterEl.hidden = false;
                counterEl.textContent = (currentIndex + 1) + ' / ' + currentGroup.length;
            } else {
                counterEl.hidden = true;
            }
        }
        syncWinnerState(item);
    }

    function show(src, caption, group, index) {
        currentGroup = group || [{ src: src, caption: caption || '', isWinner: false }];
        currentIndex = index >= 0 ? index : 0;
        var o = getOrCreateOverlay();
        o.querySelector('.lightbox-prev').style.display = currentGroup.length > 1 ? '' : 'none';
        o.querySelector('.lightbox-next').style.display = currentGroup.length > 1 ? '' : 'none';
        o.classList.add('lightbox-open');
        document.body.style.overflow = 'hidden';
        document.body.style.perspective = 'none';
        document.body.style.webkitPerspective = 'none';
        renderCurrent();
    }

    function close() {
        if (!overlay) return;
        overlay.classList.remove('lightbox-open', 'lightbox-overlay--winner');
        document.body.style.overflow = '';
        document.body.style.perspective = '';
        document.body.style.webkitPerspective = '';
        stopWinnerMusic(false);
    }

    function prev() {
        if (currentGroup.length <= 1) return;
        currentIndex = (currentIndex - 1 + currentGroup.length) % currentGroup.length;
        renderCurrent();
    }

    function next() {
        if (currentGroup.length <= 1) return;
        currentIndex = (currentIndex + 1) % currentGroup.length;
        renderCurrent();
    }

    function applyWinnerButtonState(form, isWinner) {
        var btn = form.querySelector('.photo-winner-btn');
        if (btn) {
            btn.classList.toggle('is-active', isWinner);
            btn.setAttribute('aria-pressed', isWinner ? 'true' : 'false');
            btn.setAttribute(
                'aria-label',
                isWinner
                    ? 'Убрать отметку «На фото победители»'
                    : 'Отметить «На фото победители»'
            );
            btn.setAttribute(
                'title',
                isWinner
                    ? 'На фото победители (играет музыка) — нажмите, чтобы снять отметку'
                    : 'Отметить: на фото победители (включить победную музыку)'
            );
        }
        var container = form.parentElement;
        if (!container) return;
        var link = container.querySelector('a.js-lightbox');
        if (!link) return;
        if (isWinner) {
            link.setAttribute('data-lightbox-winner', '1');
        } else {
            link.removeAttribute('data-lightbox-winner');
        }
    }

    document.addEventListener('visibilitychange', function () {
        if (document.hidden) {
            stopWinnerMusic(true);
        }
    });

    document.addEventListener('DOMContentLoaded', function () {
        if (
            winnerAudioSrc &&
            document.querySelector('a.js-lightbox[data-lightbox-winner="1"], [data-winner-toggle-form]')
        ) {
            getOrCreateAudio();
        }

        document.body.addEventListener('click', function (e) {
            var a = e.target.closest('a.js-lightbox');
            if (!a) return;
            e.preventDefault();
            var src = a.getAttribute('data-lightbox-src') || a.getAttribute('href');
            var caption = a.getAttribute('data-lightbox-caption') || '';
            var groupId = a.getAttribute('data-lightbox-group') || 'default';
            var links = document.querySelectorAll('a.js-lightbox[data-lightbox-group="' + groupId + '"]');
            var group = [];
            var index = 0;
            for (var i = 0; i < links.length; i++) {
                var s = links[i].getAttribute('data-lightbox-src') || links[i].getAttribute('href');
                var c = links[i].getAttribute('data-lightbox-caption') || '';
                var w = links[i].getAttribute('data-lightbox-winner') === '1';
                if (links[i] === a) index = i;
                group.push({ src: s, caption: c, isWinner: w });
            }
            show(src, caption, group, index);
        });

        document.body.addEventListener('submit', function (e) {
            var form = e.target.closest('form[data-winner-toggle-form]');
            if (!form || !window.fetch) return;
            e.preventDefault();
            if (form.getAttribute('data-busy') === '1') return;
            form.setAttribute('data-busy', '1');

            window.fetch(form.action, {
                method: 'POST',
                body: new window.FormData(form),
                credentials: 'same-origin',
                headers: { 'X-Requested-With': 'XMLHttpRequest' }
            })
                .then(function (resp) {
                    if (!resp.ok) throw new Error('HTTP ' + resp.status);
                    return resp.json();
                })
                .then(function (data) {
                    if (data && data.ok) {
                        applyWinnerButtonState(form, Boolean(data.is_winner_photo));
                    }
                })
                .catch(function () {
                    form.removeAttribute('data-busy');
                    form.submit();
                })
                .finally(function () {
                    form.removeAttribute('data-busy');
                });
        });
    });
})();
