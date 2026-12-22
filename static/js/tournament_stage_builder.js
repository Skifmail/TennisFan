const builder = document.querySelector('form[data-stage-builder]');
if (builder) {
    const kind = builder.elements.kind;
    const tourInput = builder.elements.tour_name;
    const note = builder.querySelector('[data-selection]');
    const formatHint = builder.querySelector('[data-format-hint]');
    const rosterHint = builder.querySelector('[data-roster-hint]');
    const submitBtn = builder.querySelector('[data-stage-submit]');
    const seedInputs = builder.querySelectorAll('[data-seed]');
    const memberCheckboxes = Array.from(builder.querySelectorAll('[name="members"]'));

    const descriptions = {
        custom_round: 'Круговая сетка: каждый выбранный участник сыграет с каждым по одному матчу.',
        custom_knockout: 'Олимпийская сетка: победитель проходит дальше. При неполной сетке первые номера посева проходят первый круг без игры.',
        custom_places: 'Сетка с розыгрышем мест: и победители, и проигравшие продолжают играть за итоговые места. Следующий круг появится после завершения текущего.',
        custom_matches: 'Свободные матчи: создаётся пустой этап, в который вы вручную добавляете любые пары (неполный круг, матч за 3-е место, переигровки и т.д.).'
    };

    const rosterHints = {
        custom_round: 'Отметьте участников этой группы (минимум двоих).',
        custom_knockout: 'Отметьте участников сетки (минимум двоих) и при необходимости измените номера посева справа.',
        custom_places: 'Отметьте участников сетки (минимум двоих) и при необходимости измените номера посева справа.',
        custom_matches: 'Участников можно не отмечать — вы сможете выбрать любые пары сразу после создания этапа.'
    };

    const totalSelectable = memberCheckboxes.filter((cb) => !cb.disabled).length;

    const update = () => {
        const selected = memberCheckboxes.filter((cb) => cb.checked).length;
        if (note) {
            note.textContent = kind.value === 'custom_matches'
                ? 'Выбрано: ' + selected + ' (необязательно)'
                : 'Выбрано: ' + selected + ' из ' + totalSelectable;
        }
        if (formatHint) {
            formatHint.textContent = descriptions[kind.value] || '';
        }
        if (rosterHint) {
            rosterHint.textContent = rosterHints[kind.value] || '';
        }
        if (submitBtn) {
            submitBtn.textContent = kind.value === 'custom_matches'
                ? 'Создать этап свободных матчей'
                : 'Создать этап и матчи';
        }
        for (const seed of seedInputs) {
            const selectedMember = seed.closest('.stage-builder__member').querySelector('[name="members"]').checked;
            seed.hidden = kind.value === 'custom_round' || kind.value === 'custom_matches' || !selectedMember;
        }
    };

    builder.querySelectorAll('[data-tour-chip]').forEach((chip) => {
        chip.addEventListener('click', () => {
            if (tourInput) {
                tourInput.value = chip.getAttribute('data-tour-chip') || '';
                tourInput.focus();
            }
        });
    });

    const selectAllBtn = builder.querySelector('[data-select-all-members]');
    if (selectAllBtn) {
        selectAllBtn.addEventListener('click', () => {
            memberCheckboxes.forEach((cb) => {
                if (!cb.disabled) cb.checked = true;
            });
            update();
        });
    }

    const clearAllBtn = builder.querySelector('[data-clear-all-members]');
    if (clearAllBtn) {
        clearAllBtn.addEventListener('click', () => {
            memberCheckboxes.forEach((cb) => {
                if (!cb.disabled) cb.checked = false;
            });
            update();
        });
    }

    builder.addEventListener('change', update);
    update();
}

const placementForm = document.querySelector('[data-placement-form]');
const placementPreview = document.getElementById('placement-preview');
if (placementForm && placementPreview) {
    placementForm.addEventListener('input', () => { placementPreview.hidden = true; });
}
