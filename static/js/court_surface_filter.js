/**
 * Выпадающий фильтр покрытия на странице кортов: несколько чекбоксов.
 */
(function () {
    "use strict";

    function serialize(wrap) {
        var values = [];
        wrap.querySelectorAll('input[type="checkbox"]:checked').forEach(function (box) {
            values.push(box.value);
        });
        return values.join("|");
    }

    function selectedLabel(wrap) {
        var checked = wrap.querySelectorAll('input[type="checkbox"]:checked');
        if (!checked.length) {
            return "Все покрытия";
        }
        var labels = [];
        checked.forEach(function (box) {
            var text = box.parentElement ? (box.parentElement.textContent || "").trim() : "";
            if (text) {
                labels.push(text);
            }
        });
        return labels.join(", ");
    }

    function closeDropdown(wrap, submitIfChanged) {
        var dropdown = wrap.querySelector(".club-filter-select__dropdown");
        var toggle = wrap.querySelector(".club-filter-select__toggle");
        if (!dropdown || !toggle) {
            return;
        }
        var wasOpen = !dropdown.hidden;
        dropdown.hidden = true;
        toggle.setAttribute("aria-expanded", "false");
        wrap.classList.remove("club-filter-select--open");
        var form = wrap.closest("form");
        if (form) {
            form.classList.remove("club-filter-dropdown-open");
        }
        if (
            wasOpen &&
            submitIfChanged &&
            wrap.getAttribute("data-auto-submit") === "1" &&
            form &&
            serialize(wrap) !== wrap.getAttribute("data-initial-surfaces")
        ) {
            form.submit();
        }
    }

    function openDropdown(wrap) {
        var dropdown = wrap.querySelector(".club-filter-select__dropdown");
        var toggle = wrap.querySelector(".club-filter-select__toggle");
        if (!dropdown || !toggle) {
            return;
        }
        dropdown.hidden = false;
        toggle.setAttribute("aria-expanded", "true");
        wrap.classList.add("club-filter-select--open");
        var form = wrap.closest("form");
        if (form) {
            form.classList.add("club-filter-dropdown-open");
        }
    }

    function initWrap(wrap) {
        var toggle = wrap.querySelector(".club-filter-select__toggle");
        var dropdown = wrap.querySelector(".club-filter-select__dropdown");
        var currentLabel = wrap.querySelector(".club-filter-select__current");
        if (!toggle || !dropdown || !currentLabel) {
            return;
        }
        wrap.setAttribute("data-initial-surfaces", serialize(wrap));

        toggle.addEventListener("click", function (event) {
            event.preventDefault();
            event.stopPropagation();
            if (dropdown.hidden) {
                openDropdown(wrap);
            } else {
                closeDropdown(wrap, true);
            }
        });

        document.addEventListener("click", function (event) {
            if (!wrap.contains(/** @type {Node} */ (event.target))) {
                closeDropdown(wrap, true);
            }
        });

        wrap.addEventListener("keydown", function (event) {
            if (event.key === "Escape") {
                closeDropdown(wrap, true);
                toggle.focus();
            }
        });

        wrap.querySelectorAll('input[type="checkbox"]').forEach(function (box) {
            box.addEventListener("click", function (event) {
                event.stopPropagation();
            });
            box.addEventListener("change", function () {
                var option = box.closest(".court-surface-filter__option");
                if (option) {
                    option.classList.toggle("is-selected", box.checked);
                }
                currentLabel.textContent = selectedLabel(wrap);
            });
        });
    }

    document.querySelectorAll("[data-court-surface-filter]").forEach(initWrap);

    function initNameSearch() {
        var form = document.querySelector(".filter-bar");
        if (!form) {
            return;
        }
        var input = form.querySelector("[data-court-name-search]");
        if (!input) {
            return;
        }
        var timer = null;
        var lastSubmitted = input.value;
        var activeController = null;

        function buildQueryParams() {
            var formData = new FormData(form);
            var params = new URLSearchParams();
            formData.forEach(function (value, key) {
                var str = String(value);
                if (key === "q" || key === "city") {
                    str = str.trim();
                }
                if (str !== "") {
                    params.append(key, str);
                }
            });
            return params;
        }

        function fetchResults() {
            var resultsEl = document.querySelector("[data-court-results]");
            if (!resultsEl || typeof window.fetch !== "function") {
                form.submit();
                return;
            }
            if (activeController) {
                activeController.abort();
            }
            var controller = typeof AbortController === "function" ? new AbortController() : null;
            activeController = controller;

            var publicParams = buildQueryParams();
            var fetchParams = new URLSearchParams(publicParams.toString());
            fetchParams.set("partial", "1");

            var basePath = form.getAttribute("action") || window.location.pathname;
            var fetchUrl = basePath + "?" + fetchParams.toString();
            var publicUrl = publicParams.toString()
                ? basePath + "?" + publicParams.toString()
                : basePath;

            resultsEl.setAttribute("aria-busy", "true");
            resultsEl.style.opacity = "0.65";

            fetch(fetchUrl, {
                method: "GET",
                credentials: "same-origin",
                headers: { "X-Requested-With": "XMLHttpRequest" },
                signal: controller ? controller.signal : undefined,
            })
                .then(function (response) {
                    if (!response.ok) {
                        throw new Error("HTTP " + response.status);
                    }
                    return response.text();
                })
                .then(function (html) {
                    var wrapper = document.createElement("div");
                    wrapper.innerHTML = html;
                    var nextResults = wrapper.querySelector("[data-court-results]");
                    if (!nextResults) {
                        form.submit();
                        return;
                    }
                    var currentResults = document.querySelector("[data-court-results]");
                    if (currentResults && currentResults.parentNode) {
                        currentResults.parentNode.replaceChild(nextResults, currentResults);
                    }
                    var countLabel = nextResults.getAttribute("data-courts-count-label");
                    var countEl = document.querySelector("[data-courts-count]");
                    if (countEl && countLabel !== null) {
                        countEl.textContent = countLabel;
                    }
                    var fieldWrap = input.closest(".courts-filters__field");
                    if (fieldWrap) {
                        fieldWrap.classList.toggle("is-active", Boolean(input.value.trim()));
                    }
                    if (window.history && typeof window.history.replaceState === "function") {
                        window.history.replaceState(null, "", publicUrl);
                    }
                })
                .catch(function (err) {
                    if (err && err.name === "AbortError") {
                        return;
                    }
                    var currentResults = document.querySelector("[data-court-results]");
                    if (currentResults) {
                        currentResults.removeAttribute("aria-busy");
                        currentResults.style.opacity = "";
                    }
                    form.submit();
                });
        }

        input.addEventListener("input", function () {
            if (timer) {
                clearTimeout(timer);
            }
            timer = setTimeout(function () {
                if (input.value === lastSubmitted) {
                    return;
                }
                lastSubmitted = input.value;
                fetchResults();
            }, 350);
        });
    }

    initNameSearch();
})();
