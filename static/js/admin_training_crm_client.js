/* Автоподстановка контактов при выборе зарегистрированного игрока в форме клиента CRM */
(function () {
    "use strict";

    function fillIfBlank(fieldId, value) {
        if (!value) return;
        const el = document.getElementById(fieldId);
        if (!el) return;
        if (!el.value || !el.value.trim()) {
            el.value = value;
            /* Дать маске телефона переформатировать подставленное значение */
            if (fieldId === "id_phone" || fieldId === "id_whatsapp") {
                el.dispatchEvent(new Event("input", { bubbles: true }));
            }
        }
    }

    function applyPlayerDefaults(playerId) {
        if (!playerId) return;
        const basePath = window.location.pathname.replace(/\/(?:add|\d+\/change)\/?$/, "");
        fetch(basePath + "/player-defaults/" + encodeURIComponent(playerId) + "/", {
            credentials: "same-origin",
            headers: { Accept: "application/json" },
        })
            .then(function (resp) {
                return resp.ok ? resp.json() : null;
            })
            .then(function (data) {
                if (!data) return;
                fillIfBlank("id_full_name", data.full_name);
                fillIfBlank("id_phone", data.phone);
                fillIfBlank("id_whatsapp", data.whatsapp);
                fillIfBlank("id_telegram", data.telegram);
                fillIfBlank("id_max_contact", data.max_contact);
                fillIfBlank("id_email", data.email);
                fillIfBlank("id_city", data.city);
                fillIfBlank("id_skill_level", data.skill_level);
            })
            .catch(function () {});
    }

    document.addEventListener("DOMContentLoaded", function () {
        const playerInput = document.getElementById("id_player");
        if (!playerInput) return;

        let lastValue = playerInput.value;
        playerInput.addEventListener("change", function () {
            if (playerInput.value && playerInput.value !== lastValue) {
                lastValue = playerInput.value;
                applyPlayerDefaults(playerInput.value);
            }
        });

        /* Поддержка raw_id_fields popup в Django Admin (dismissRelatedLookupPopup) */
        const origDismiss = window.dismissRelatedLookupPopup;
        if (typeof origDismiss === "function") {
            window.dismissRelatedLookupPopup = function (win, chosenId) {
                origDismiss.apply(this, arguments);
                if (playerInput.value && playerInput.value !== lastValue) {
                    lastValue = playerInput.value;
                    applyPlayerDefaults(playerInput.value);
                }
            };
        }
    });
})();
