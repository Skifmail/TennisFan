(function () {
    'use strict';

    function init() {
        document.querySelectorAll('button[data-type-prices-add]').forEach(function (btn) {
            var container = btn.closest('[data-next-extra-index]');
            if (!container) return;
            var tbody = container.querySelector('tbody');
            if (!tbody) return;
            var baseName = btn.getAttribute('data-type-prices-add');
            var maxExtra = parseInt(container.getAttribute('data-max-extra') || '10', 10);

            btn.addEventListener('click', function () {
                var idx = parseInt(container.getAttribute('data-next-extra-index') || '0', 10);
                if (idx >= maxExtra) return;
                var safeIdx = 'extra_' + idx;
                var row = document.createElement('tr');
                row.innerHTML =
                    '<td style="padding:4px 8px;">' +
                    '<input type="checkbox" name="' + baseName + '_extra_enabled_' + safeIdx + '" ' +
                    'id="id_' + baseName + '_extra_enabled_' + safeIdx + '"></td>' +
                    '<td style="padding:4px 8px;">' +
                    '<input type="text" name="' + baseName + '_extra_label_' + safeIdx + '" ' +
                    'id="id_' + baseName + '_extra_label_' + safeIdx + '" value="" ' +
                    'placeholder="Свой тип тренировки" style="width: 220px;"></td>' +
                    '<td style="padding:4px 8px;">' +
                    '<input type="number" name="' + baseName + '_extra_price_' + safeIdx + '" ' +
                    'id="id_' + baseName + '_extra_price_' + safeIdx + '" value="" ' +
                    'step="1" min="0" style="width: 120px;"></td>' +
                    '</tr>';
                tbody.appendChild(row);
                container.setAttribute('data-next-extra-index', String(idx + 1));
            });
        });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }
})();
