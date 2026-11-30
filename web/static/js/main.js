/**
 * BLBOUNI Clash of Clans - Moderní frontend JS
 * Bez emoji, čisté SVG ikony, rychlé klientské řazení, kopírování do schránky a filtry.
 */

document.addEventListener("DOMContentLoaded", function () {
    initMobileNav();
    initClipboardCopy();
    initTableSorting();
    initLiveSearch();
    initTabs();
    initPlayerFilters();
    initCommandSearch();
    initPlayerTimeline();
    initAttackHistoryDrawers();
});

/**
 * 1. Mobilní navigace (Toggle a zavření při kliknutí mimo)
 */
function initMobileNav() {
    const btn = document.getElementById("mobile-menu-btn");
    const menu = document.getElementById("mobile-menu");
    if (!btn || !menu) return;

    btn.addEventListener("click", function (e) {
        e.stopPropagation();
        menu.classList.toggle("hidden");
    });

    document.addEventListener("click", function (e) {
        if (!menu.classList.contains("hidden") && !menu.contains(e.target) && !btn.contains(e.target)) {
            menu.classList.add("hidden");
        }
    });
}

/**
 * 2. Kopírování tagů a textu do schránky s okamžitou vizuální odezvou
 *    Podporuje [data-copy] i [data-copy-target] (např. Discord souhrn).
 */
function initClipboardCopy() {
    document.addEventListener("click", function (e) {
        const copyBtn = e.target.closest("[data-copy], [data-copy-target]");
        if (!copyBtn) return;

        e.preventDefault();

        let textToCopy = "";
        const targetSelector = copyBtn.getAttribute("data-copy-target");
        if (targetSelector) {
            let targetEl = null;
            try {
                targetEl = document.querySelector(targetSelector);
            } catch (_) {
                targetEl = null;
            }
            if (!targetEl && !targetSelector.startsWith("#")) {
                targetEl = document.getElementById(targetSelector);
            }
            if (!targetEl) return;

            textToCopy = typeof targetEl.value === "string"
                ? targetEl.value.trim()
                : (targetEl.textContent || "").trim();
        } else {
            textToCopy = copyBtn.getAttribute("data-copy") || copyBtn.textContent.trim();
        }

        if (!textToCopy) return;

        const copySuccess = () => {
            if (copyBtn._copyTimer) {
                clearTimeout(copyBtn._copyTimer);
                copyBtn._copyTimer = null;
            }

            if (!copyBtn.hasAttribute("data-original-html")) {
                copyBtn.setAttribute("data-original-html", copyBtn.innerHTML);
            }

            const badge = copyBtn.querySelector(".copy-feedback");
            if (badge) {
                badge.textContent = "Zkopírováno!";
                badge.classList.remove("opacity-0");
                badge.classList.add("opacity-100");
                copyBtn.classList.add("border-emerald-500/50", "text-emerald-400");
                const icon = copyBtn.querySelector("svg");
                if (icon) {
                    icon.innerHTML = '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />';
                }
            } else if (targetSelector) {
                copyBtn.classList.add("border-emerald-500/50", "text-emerald-400");
                copyBtn.innerHTML = '<svg class="w-3.5 h-3.5 text-emerald-400 flex-shrink-0" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.25" d="M5 13l4 4L19 7" /></svg><span>Zkopírováno!</span>';
            } else {
                copyBtn.classList.add("border-emerald-500/50", "text-emerald-400");
                const icon = copyBtn.querySelector("svg");
                if (icon) {
                    icon.innerHTML = '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />';
                }
            }

            copyBtn._copyTimer = setTimeout(() => {
                copyBtn.classList.remove("border-emerald-500/50", "text-emerald-400");
                if (badge) {
                    badge.classList.remove("opacity-100");
                    badge.classList.add("opacity-0");
                }
                const orig = copyBtn.getAttribute("data-original-html");
                if (orig !== null) {
                    copyBtn.innerHTML = orig;
                    copyBtn.removeAttribute("data-original-html");
                }
                copyBtn._copyTimer = null;
            }, 1800);
        };

        if (navigator.clipboard && window.isSecureContext) {
            navigator.clipboard.writeText(textToCopy).then(copySuccess).catch(() => fallbackCopy(textToCopy, copySuccess));
        } else {
            fallbackCopy(textToCopy, copySuccess);
        }
    });
}

function fallbackCopy(text, callback) {
    const textArea = document.createElement("textarea");
    textArea.value = text;
    textArea.style.position = "fixed";
    textArea.style.left = "-999999px";
    textArea.style.top = "-999999px";
    document.body.appendChild(textArea);
    textArea.focus();
    textArea.select();
    try {
        document.execCommand("copy");
        if (callback) callback();
    } catch (err) {
        console.error("Kopírování selhalo:", err);
    }
    textArea.remove();
}

/**
 * 3. Klientské řazení tabulek (Table Sort) + mobilní quick-sort pilulky
 */
const SORT_ICON_NEUTRAL = "↕";
const SORT_ICON_ASC = "↑";
const SORT_ICON_DESC = "↓";

function clanRank(val) {
    const clean = (val || "").trim().toUpperCase();
    if (clean === "BLBOUNI") return 0;
    if (clean.includes("BÉČKO") || clean.includes("BECKO")) return 1;
    if (clean === "C - BLBOUNI" || clean.startsWith("C -") || clean.startsWith("C-")) return 2;
    return 3;
}

function compareClans(valA, valB) {
    const cleanA = (valA || "").trim().toUpperCase();
    const cleanB = (valB || "").trim().toUpperCase();
    if (cleanA === cleanB) return 0;

    const rankA = clanRank(cleanA);
    const rankB = clanRank(cleanB);
    if (rankA !== rankB) return rankA - rankB;

    return cleanA.localeCompare(cleanB, "cs", { sensitivity: "base" });
}

function parseNumeric(str) {
    if (!str || str === "-" || str === "-" || str === "N/A") return -999999999;

    // Formát zlomku: "18 / 20" nebo "18/20"
    if (str.includes("/") && !str.includes(".")) {
        const parts = str.split("/");
        const num = parseFloat(parts[0].replace(/\s+/g, ""));
        const den = parseFloat(parts[1].replace(/\s+/g, ""));
        if (!isNaN(num) && !isNaN(den) && den > 0) {
            return (num / den) * 100;
        }
        return isNaN(num) ? -999999999 : num;
    }

    const clean = str.replace(/%/g, "").replace(/\s+/g, "").replace(/,/g, ".");
    const parsed = parseFloat(clean);
    return isNaN(parsed) ? -999999999 : parsed;
}

function initTableSorting() {
    const tables = document.querySelectorAll("table[data-sortable]");

    tables.forEach((table) => {
        const headers = Array.from(table.querySelectorAll("thead th"));

        let currentSortCol = -1;
        let isAscending = true;

        function sortByColumn(colIndex) {
            const header = headers[colIndex];
            if (!header || !header.hasAttribute("data-sort")) return;

            const tbody = table.querySelector("tbody");
            if (!tbody) return;

            tbody.querySelectorAll("tr.attack-history-row").forEach((el) => el.remove());
            tbody.querySelectorAll("[aria-expanded='true']").forEach((btn) => btn.setAttribute("aria-expanded", "false"));

            const rows = Array.from(tbody.querySelectorAll("tr:not(.no-filter)"));
            if (rows.length <= 1) return;

            const sortType = header.getAttribute("data-sort") || "text";

            if (currentSortCol === colIndex) {
                isAscending = !isAscending;
            } else {
                currentSortCol = colIndex;
                isAscending = sortType === "text" || sortType === "clan";
            }

            // Aktualizace hlaviček tabulky
            headers.forEach((h, idx) => {
                if (!h.hasAttribute("data-sort")) return;
                const ind = h.querySelector(".sort-indicator");
                if (idx === colIndex) {
                    h.classList.add("text-amber-400");
                    if (ind) {
                        ind.textContent = isAscending ? SORT_ICON_ASC : SORT_ICON_DESC;
                        ind.className = "sort-indicator ml-1 font-mono text-amber-400";
                    }
                } else {
                    h.classList.remove("text-amber-400");
                    if (ind) {
                        ind.textContent = SORT_ICON_NEUTRAL;
                        ind.className = "sort-indicator ml-1 font-mono text-[#8b929e] opacity-70";
                    }
                }
            });

            rows.sort((rowA, rowB) => {
                const cellA = rowA.children[colIndex];
                const cellB = rowB.children[colIndex];
                if (!cellA || !cellB) return 0;

                const valA = (cellA.getAttribute("data-val") ?? cellA.textContent).trim();
                const valB = (cellB.getAttribute("data-val") ?? cellB.textContent).trim();

                if (sortType === "clan") {
                    const res = compareClans(valA, valB);
                    return isAscending ? res : -res;
                } else if (sortType === "number" || sortType === "percent") {
                    const numA = parseNumeric(valA);
                    const numB = parseNumeric(valB);
                    if (isNaN(numA) && isNaN(numB)) return 0;
                    if (isNaN(numA)) return isAscending ? -1 : 1;
                    if (isNaN(numB)) return isAscending ? 1 : -1;
                    return isAscending ? numA - numB : numB - numA;
                } else {
                    return isAscending
                        ? valA.localeCompare(valB, "cs", { sensitivity: "base" })
                        : valB.localeCompare(valA, "cs", { sensitivity: "base" });
                }
            });

            rows.forEach((row, i) => {
                tbody.appendChild(row);
                const indexCell = row.querySelector(".row-index");
                if (indexCell) {
                    indexCell.textContent = (i + 1).toString();
                }
            });
        }

        headers.forEach((header, colIndex) => {
            if (!header.hasAttribute("data-sort")) return;

            header.classList.add("cursor-pointer", "select-none", "hover:text-amber-400", "transition-colors");

            if (!header.querySelector(".sort-indicator")) {
                const indicator = document.createElement("span");
                indicator.className = "sort-indicator ml-1 font-mono text-[#8b929e] opacity-70";
                indicator.textContent = SORT_ICON_NEUTRAL;
                header.appendChild(indicator);
            }

            header.addEventListener("click", () => sortByColumn(colIndex));
        });
    });
}

/**
 * 4. Živé vyhledávání v tabulkách
 */
function initLiveSearch() {
    const searchInputs = document.querySelectorAll("input[data-filter-table]");

    searchInputs.forEach((input) => {
        const targetSelector = input.getAttribute("data-filter-table");
        const countSelector = input.getAttribute("data-count-target");
        const table = document.querySelector(targetSelector);
        if (!table) return;

        const tbody = table.querySelector("tbody");
        if (!tbody) return;

        const counter = countSelector ? document.querySelector(countSelector) : null;

        input.addEventListener("input", function () {
            const query = this.value.toLowerCase().trim();
            const terms = query.split(/\s+/).filter(Boolean);
            const rows = tbody.querySelectorAll("tr");
            let visibleCount = 0;

            rows.forEach((row) => {
                if (row.classList.contains("no-filter")) return;

                const text = row.textContent.toLowerCase();
                const matches = terms.every((term) => text.includes(term));

                if (matches) {
                    row.style.display = "";
                    visibleCount++;
                } else {
                    row.style.display = "none";
                }
            });

            if (counter) {
                counter.textContent = visibleCount.toString();
            }

            let noResultRow = tbody.querySelector(".no-results-row");
            if (visibleCount === 0 && terms.length > 0) {
                if (!noResultRow) {
                    noResultRow = document.createElement("tr");
                    noResultRow.className = "no-results-row no-filter";
                    const colCount = table.querySelectorAll("thead th").length || 6;
                    noResultRow.innerHTML = `
                        <td colspan="${colCount}" class="py-8 text-center text-zinc-500 text-sm">
                            Nenalezen žádný záznam pro hledaný výraz "<span class="text-amber-400 font-medium">${query}</span>".
                        </td>
                    `;
                    tbody.appendChild(noResultRow);
                } else {
                    noResultRow.style.display = "";
                    const span = noResultRow.querySelector("span.text-amber-400");
                    if (span) span.textContent = query;
                }
            } else if (noResultRow) {
                noResultRow.style.display = "none";
            }
        });
    });
}

/**
 * 5. Pokročilé filtrování seznamu hráčů (/players)
 */
function initPlayerFilters() {
    const table = document.getElementById("players-table");
    if (!table) return;

    const tbody = table.querySelector("tbody");
    if (!tbody) return;

    const searchInput = document.getElementById("player-search-input");
    const clanFilter = document.getElementById("player-clan-filter");
    const warPrefButtons = document.querySelectorAll("[data-filter-warpref]");
    const countDisplay = document.getElementById("players-count-badge");

    let currentWarPref = "all";

    function applyFilters() {
        const query = searchInput ? searchInput.value.toLowerCase().trim() : "";
        const terms = query.split(/\s+/).filter(Boolean);
        const selectedClan = clanFilter ? clanFilter.value.trim() : "";

        const rows = tbody.querySelectorAll("tr:not(.no-filter)");
        let visibleCount = 0;

        rows.forEach((row) => {
            const rowText = row.textContent.toLowerCase();
            const rowClan = (row.getAttribute("data-clan-tag") || "").trim();
            const rowWarPref = (row.getAttribute("data-war-pref") || "").trim().toUpperCase();

            const matchesText = terms.length === 0 || terms.every((t) => rowText.includes(t));
            const matchesClan = !selectedClan || rowClan === selectedClan;
            const matchesWarPref = currentWarPref === "all" || rowWarPref === currentWarPref;

            if (matchesText && matchesClan && matchesWarPref) {
                row.style.display = "";
                visibleCount++;
            } else {
                row.style.display = "none";
            }
        });

        if (countDisplay) {
            countDisplay.textContent = visibleCount.toString();
        }

        let noResultRow = tbody.querySelector(".no-results-row");
        if (visibleCount === 0) {
            if (!noResultRow) {
                noResultRow = document.createElement("tr");
                noResultRow.className = "no-results-row no-filter";
                const colCount = table.querySelectorAll("thead th").length || 7;
                noResultRow.innerHTML = `
                    <td colspan="${colCount}" class="py-10 text-center text-zinc-500 text-sm">
                        Žádný hráč neodpovídá zvoleným filtrům.
                    </td>
                `;
                tbody.appendChild(noResultRow);
            } else {
                noResultRow.style.display = "";
            }
        } else if (noResultRow) {
            noResultRow.style.display = "none";
        }
    }

    if (searchInput) {
        searchInput.addEventListener("input", applyFilters);
    }
    if (clanFilter) {
        clanFilter.addEventListener("change", applyFilters);
    }
    if (warPrefButtons.length > 0) {
        warPrefButtons.forEach((btn) => {
            btn.addEventListener("click", function () {
                warPrefButtons.forEach((b) => {
                    b.classList.remove("bg-amber-400/20", "text-amber-400", "border-amber-400/40");
                    b.classList.add("text-zinc-400", "border-white/[0.08]", "hover:text-zinc-200");
                });
                this.classList.remove("text-zinc-400", "border-white/[0.08]", "hover:text-zinc-200");
                this.classList.add("bg-amber-400/20", "text-amber-400", "border-amber-400/40");
                currentWarPref = this.getAttribute("data-filter-warpref");
                applyFilters();
            });
        });
    }
}

/**
 * 6. Přepínání záložek (Tabs) pro detail hráče
 */
function initTabs() {
    const tabButtons = document.querySelectorAll("[data-tab-target]");
    if (tabButtons.length === 0) return;

    function activateTab(targetId) {
        const allPanes = document.querySelectorAll(".tab-pane");
        allPanes.forEach((pane) => {
            pane.classList.add("hidden");
        });

        tabButtons.forEach((btn) => {
            btn.classList.remove("active", "border-amber-400", "text-amber-400", "text-white", "bg-zinc-800/80");
            btn.classList.add("border-transparent", "text-zinc-400", "hover:text-zinc-200", "hover:border-zinc-700");
            btn.setAttribute("aria-selected", "false");
        });

        const targetPane = document.querySelector(targetId);
        if (targetPane) {
            targetPane.classList.remove("hidden");
        }

        const activeBtn = document.querySelector(`[data-tab-target="${targetId}"]`);
        if (activeBtn) {
            activeBtn.classList.remove("border-transparent", "text-zinc-400", "hover:text-zinc-200", "hover:border-zinc-700");
            activeBtn.classList.add("active", "border-amber-400", "text-white");
            activeBtn.setAttribute("aria-selected", "true");
        }
    }

    tabButtons.forEach((btn) => {
        btn.addEventListener("click", function (e) {
            e.preventDefault();
            const targetId = this.getAttribute("data-tab-target");
            activateTab(targetId);
            if (history.pushState) {
                history.pushState(null, null, targetId);
            } else {
                location.hash = targetId;
            }
        });
    });

    function activateFromHash() {
        if (!window.location.hash) return;
        const hashTarget = document.querySelector(`[data-tab-target="${window.location.hash}"]`);
        if (hashTarget) {
            activateTab(window.location.hash);
        }
    }

    activateFromHash();
    window.addEventListener("hashchange", activateFromHash);
}

function escapeHtml(str) {
    return String(str || "")
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;")
        .replace(/'/g, "&#39;");
}

/**
 * 7. Globální příkazové vyhledávání hráčů v hlavičce (#cmd-search-input)
 */
function initCommandSearch() {
    const input = document.getElementById("cmd-search-input");
    const resultsEl = document.getElementById("cmd-search-results");
    if (!input || !resultsEl) return;

    const clearBtn = document.getElementById("cmd-search-clear");
    const hintEl = document.getElementById("cmd-search-hint");

    let debounceTimer = null;
    let activeController = null;
    let activeIndex = -1;
    let currentItems = [];

    function parseCommandQuery(raw) {
        const leftTrimmed = (raw || "").replace(/^\s+/, "");
        const trimmed = (raw || "").trim();

        if (/^bilance\s+/i.test(leftTrimmed)) {
            return {
                rawInput: trimmed,
                hash: "#bilance",
                query: leftTrimmed.replace(/^bilance\s+/i, "").trim(),
            };
        }
        if (/^(absence|historie)\s+/i.test(leftTrimmed)) {
            return {
                rawInput: trimmed,
                hash: "#historie",
                query: leftTrimmed.replace(/^(absence|historie)\s+/i, "").trim(),
            };
        }
        return {
            rawInput: trimmed,
            hash: "",
            query: trimmed,
        };
    }

    function updateAuxControls() {
        const hasValue = input.value.length > 0;
        if (clearBtn) {
            clearBtn.classList.toggle("hidden", !hasValue);
        }
        if (hintEl) {
            const hideHint = hasValue || document.activeElement === input;
            hintEl.classList.toggle("hidden", hideHint);
        }
    }

    function closeDropdown() {
        resultsEl.classList.add("hidden");
        activeIndex = -1;
        updateActiveHighlight();
    }

    function openDropdown() {
        resultsEl.classList.remove("hidden");
    }

    function getResultLinks() {
        return Array.from(resultsEl.querySelectorAll("a[data-cmd-item]"));
    }

    function updateActiveHighlight() {
        const links = getResultLinks();
        links.forEach((link, idx) => {
            const isActive = idx === activeIndex;
            link.classList.toggle("cmd-active", isActive);
            link.classList.toggle("bg-white/[0.04]", isActive);
            link.classList.toggle("border-l-amber-400", isActive);
            link.classList.toggle("border-l-transparent", !isActive);
            link.setAttribute("aria-selected", isActive ? "true" : "false");
            if (isActive) {
                link.scrollIntoView({ block: "nearest" });
            }
        });
    }

    function renderResults(items, hash, query) {
        currentItems = Array.isArray(items) ? items : [];
        activeIndex = -1;

        if (currentItems.length === 0) {
            resultsEl.innerHTML = `
                <div class="px-3.5 py-4 text-center text-xs text-zinc-400">
                    <div>Nenalezen žádný hráč pro "<span class="text-amber-400 font-medium">${escapeHtml(query)}</span>".</div>
                    <div class="mt-1 text-[11px] text-zinc-500 font-mono">Tip: zkus prefix <span class="text-zinc-300">bilance</span> nebo <span class="text-zinc-300">historie</span></div>
                </div>
            `;
            openDropdown();
            return;
        }

        const targetLabel = hash === "#bilance" ? "-> Bilance" : (hash === "#historie" ? "-> Historie" : "");

        const html = currentItems.map((item, idx) => {
            const cleanTag = item.clean_tag || String(item.tag || "").replace(/^#/, "");
            const href = `/players/${encodeURIComponent(cleanTag)}${hash}`;
            const displayTag = item.tag || `#${cleanTag}`;
            const clanName = item.clan_name ? escapeHtml(item.clan_name) : "Bez klanu";
            const thBadge = (item.town_hall !== null && item.town_hall !== undefined && item.town_hall !== "")
                ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-zinc-800/90 text-zinc-300 border border-white/[0.06]">TH ${escapeHtml(item.town_hall)}</span>`
                : "";
            const statusPill = item.is_active
                ? `<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-emerald-500/10 text-emerald-400 border border-emerald-500/25">Momentální</span>`
                : `<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-zinc-800 text-zinc-400 border border-white/[0.06]">Bývalý</span>`;
            const targetBadge = targetLabel
                ? `<span class="px-2 py-0.5 rounded text-[10px] font-mono font-semibold bg-amber-400/15 text-amber-300 border border-amber-400/30">${escapeHtml(targetLabel)}</span>`
                : "";

            return `
                <a
                    href="${href}"
                    data-cmd-item="${idx}"
                    role="option"
                    aria-selected="false"
                    class="flex items-center justify-between gap-3 px-3.5 py-2.5 border-b border-white/[0.05] last:border-b-0 border-l-2 border-l-transparent hover:bg-white/[0.04] transition-colors"
                >
                    <div class="min-w-0 flex-1">
                        <div class="flex items-center gap-2 flex-wrap">
                            <span class="text-sm font-semibold text-white truncate">${escapeHtml(item.name)}</span>
                            <span class="text-xs font-mono text-amber-400/90">${escapeHtml(displayTag)}</span>
                            ${thBadge}
                        </div>
                        <div class="text-[11px] text-zinc-400 truncate mt-0.5">
                            ${clanName}
                        </div>
                    </div>
                    <div class="flex items-center gap-1.5 flex-shrink-0">
                        ${targetBadge}
                        ${statusPill}
                    </div>
                </a>
            `;
        }).join("");

        const helperFooter = `
            <div class="px-3.5 py-2 bg-zinc-950/90 border-t border-white/[0.06] flex flex-wrap items-center justify-between gap-2 text-[11px] text-zinc-500 font-mono">
                <span>Zkratky: <span class="text-zinc-300">bilance &lt;jméno&gt;</span> · <span class="text-zinc-300">absence &lt;jméno&gt;</span></span>
                <span>Enter: otevřít · Esc: zavřít</span>
            </div>
        `;

        resultsEl.innerHTML = html + helperFooter;
        openDropdown();
    }

    async function performSearch(rawValue) {
        const parsed = parseCommandQuery(rawValue);
        if (parsed.query.length < 1) {
            if (activeController) {
                activeController.abort();
                activeController = null;
            }
            currentItems = [];
            resultsEl.innerHTML = "";
            closeDropdown();
            return;
        }

        if (activeController) {
            activeController.abort();
        }
        const controller = new AbortController();
        activeController = controller;

        try {
            const url = `/api/players/search?q=${encodeURIComponent(parsed.rawInput)}`;
            const response = await fetch(url, {
                method: "GET",
                headers: { Accept: "application/json" },
                signal: controller.signal,
            });
            if (!response.ok) {
                throw new Error(`HTTP ${response.status}`);
            }
            const data = await response.json();
            if (controller.signal.aborted) return;

            const latestParsed = parseCommandQuery(input.value);
            if (latestParsed.query.length < 1) return;

            renderResults(data.results || [], latestParsed.hash, latestParsed.query);
        } catch (err) {
            if (err && err.name === "AbortError") return;
            resultsEl.innerHTML = `
                <div class="px-3.5 py-3 text-center text-xs text-rose-400">
                    Vyhledávání se nezdařilo. Zkuste to znovu.
                </div>
            `;
            openDropdown();
        } finally {
            if (activeController === controller) {
                activeController = null;
            }
        }
    }

    input.addEventListener("input", function () {
        updateAuxControls();
        if (debounceTimer) {
            clearTimeout(debounceTimer);
        }
        const parsed = parseCommandQuery(input.value);
        if (parsed.query.length < 1) {
            if (activeController) {
                activeController.abort();
                activeController = null;
            }
            currentItems = [];
            resultsEl.innerHTML = "";
            closeDropdown();
            return;
        }
        debounceTimer = setTimeout(() => {
            performSearch(input.value);
        }, 160);
    });

    input.addEventListener("focus", function () {
        updateAuxControls();
        const parsed = parseCommandQuery(input.value);
        if (parsed.query.length >= 1) {
            if (resultsEl.innerHTML.trim()) {
                openDropdown();
            } else {
                performSearch(input.value);
            }
        }
    });

    input.addEventListener("blur", function () {
        setTimeout(updateAuxControls, 120);
    });

    input.addEventListener("keydown", function (e) {
        if (e.key === "Escape") {
            e.preventDefault();
            closeDropdown();
            input.blur();
            return;
        }

        const links = getResultLinks();
        const isDropdownOpen = !resultsEl.classList.contains("hidden") && links.length > 0;

        if (e.key === "ArrowDown") {
            if (!isDropdownOpen) return;
            e.preventDefault();
            activeIndex = activeIndex < 0 ? 0 : (activeIndex + 1) % links.length;
            updateActiveHighlight();
            return;
        }

        if (e.key === "ArrowUp") {
            if (!isDropdownOpen) return;
            e.preventDefault();
            activeIndex = activeIndex < 0 ? links.length - 1 : (activeIndex - 1 + links.length) % links.length;
            updateActiveHighlight();
            return;
        }

        if (e.key === "Enter") {
            if (!isDropdownOpen) return;
            e.preventDefault();
            const targetLink = (activeIndex >= 0 && links[activeIndex]) ? links[activeIndex] : links[0];
            if (targetLink && targetLink.getAttribute("href")) {
                window.location.href = targetLink.getAttribute("href");
            }
        }
    });

    if (clearBtn) {
        clearBtn.addEventListener("click", function () {
            if (debounceTimer) clearTimeout(debounceTimer);
            if (activeController) {
                activeController.abort();
                activeController = null;
            }
            input.value = "";
            currentItems = [];
            resultsEl.innerHTML = "";
            closeDropdown();
            updateAuxControls();
            input.focus();
        });
    }

    document.addEventListener("click", function (e) {
        if (
            !input.contains(e.target) &&
            !resultsEl.contains(e.target) &&
            !(clearBtn && clearBtn.contains(e.target))
        ) {
            closeDropdown();
        }
    });

    document.addEventListener("keydown", function (e) {
        if ((e.ctrlKey || e.metaKey) && !e.altKey && e.key.toLowerCase() === "k") {
            e.preventDefault();
            input.focus();
            input.select();
            return;
        }

        if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey) {
            const active = document.activeElement;
            const tag = active ? active.tagName : "";
            const isEditable = active && (
                tag === "INPUT" ||
                tag === "TEXTAREA" ||
                tag === "SELECT" ||
                active.isContentEditable
            );
            if (!isEditable) {
                e.preventDefault();
                input.focus();
            }
        }
    });

    updateAuxControls();
}

/**
 * 8. Timeline historie hráče: 1-click filtry kategorií + stránkování po 50 položkách
 */
function initPlayerTimeline() {
    const firstFilterBtn = document.querySelector("[data-timeline-filter]");
    const section = document.getElementById("player-timeline-section")
        || document.getElementById("historie")
        || (firstFilterBtn ? firstFilterBtn.closest("section") : null);
    if (!section) return;

    const items = Array.from(section.querySelectorAll(".timeline-item[data-category]"));
    const filterButtons = Array.from(section.querySelectorAll("[data-timeline-filter]"));
    const paginationEl = section.querySelector("#timeline-pagination") || document.getElementById("timeline-pagination");
    const prevBtn = section.querySelector("#timeline-prev") || document.getElementById("timeline-prev");
    const nextBtn = section.querySelector("#timeline-next") || document.getElementById("timeline-next");
    const pageInfoEl = section.querySelector("#timeline-page-info") || document.getElementById("timeline-page-info");
    const emptyEl = section.querySelector("#timeline-empty") || section.querySelector("#timeline-empty-filter") || document.getElementById("timeline-empty");

    const PAGE_SIZE = 50;
    const activeClasses = ["bg-amber-400/15", "text-amber-300", "border-amber-400/40"];
    const inactiveClasses = ["bg-zinc-950/70", "text-zinc-400", "border-white/[0.08]", "hover:text-zinc-200", "hover:bg-white/[0.04]"];

    let currentCategory = "all";
    let currentPage = 1;

    function updatePills() {
        filterButtons.forEach((btn) => {
            const cat = btn.getAttribute("data-timeline-filter") || "all";
            const isActive = cat === currentCategory;
            activeClasses.forEach((cls) => btn.classList.toggle(cls, isActive));
            inactiveClasses.forEach((cls) => btn.classList.toggle(cls, !isActive));
            btn.setAttribute("aria-pressed", isActive ? "true" : "false");
        });
    }

    function render() {
        const filtered = items.filter((item) => {
            return currentCategory === "all" || item.getAttribute("data-category") === currentCategory;
        });

        const totalItems = filtered.length;
        const totalPages = Math.max(1, Math.ceil(totalItems / PAGE_SIZE));
        if (currentPage > totalPages) currentPage = totalPages;
        if (currentPage < 1) currentPage = 1;

        const startIdx = (currentPage - 1) * PAGE_SIZE;
        const endIdx = currentPage * PAGE_SIZE;

        items.forEach((item) => {
            item.classList.add("hidden");
        });

        const pageItems = filtered.slice(startIdx, endIdx);
        pageItems.forEach((item) => {
            item.classList.remove("hidden");
        });

        if (emptyEl) {
            emptyEl.classList.toggle("hidden", totalItems > 0);
        }

        if (pageInfoEl) {
            if (totalItems > 0) {
                const shownFrom = startIdx + 1;
                const shownTo = Math.min(endIdx, totalItems);
                pageInfoEl.textContent = `Strana ${currentPage} / ${totalPages} (${shownFrom}–${shownTo} z ${totalItems})`;
            } else {
                pageInfoEl.textContent = "0 událostí";
            }
        }

        if (prevBtn) {
            const atStart = currentPage <= 1;
            prevBtn.disabled = atStart;
            prevBtn.classList.toggle("opacity-40", atStart);
            prevBtn.classList.toggle("cursor-not-allowed", atStart);
        }

        if (nextBtn) {
            const atEnd = currentPage >= totalPages;
            nextBtn.disabled = atEnd;
            nextBtn.classList.toggle("opacity-40", atEnd);
            nextBtn.classList.toggle("cursor-not-allowed", atEnd);
        }

        if (paginationEl) {
            paginationEl.classList.toggle("hidden", totalItems <= PAGE_SIZE);
        }
    }

    filterButtons.forEach((btn) => {
        btn.addEventListener("click", function () {
            currentCategory = btn.getAttribute("data-timeline-filter") || "all";
            currentPage = 1;
            updatePills();
            render();
        });
    });

    if (prevBtn) {
        prevBtn.addEventListener("click", function () {
            if (currentPage <= 1) return;
            currentPage--;
            render();
            section.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
    }

    if (nextBtn) {
        nextBtn.addEventListener("click", function () {
            const filteredCount = items.filter((item) => {
                return currentCategory === "all" || item.getAttribute("data-category") === currentCategory;
            }).length;
            const totalPages = Math.max(1, Math.ceil(filteredCount / PAGE_SIZE));
            if (currentPage >= totalPages) return;
            currentPage++;
            render();
            section.scrollIntoView({ behavior: "smooth", block: "nearest" });
        });
    }

    updatePills();
    render();
}

/**
 * 9. Rozbalovací historie útoků (CW / CWL) v profilu hráče, přehledu válek a tabulkách
 */
function initAttackHistoryDrawers() {
    function esc(val) {
        return String(val ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    // 1) Statické rozbalovací panely na detailu hráče (player_detail.html)
    document.querySelectorAll("[data-toggle-history]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const targetId = btn.getAttribute("data-toggle-history");
            if (!targetId) return;
            const panel = document.getElementById(targetId);
            if (!panel) return;

            const isHidden = panel.classList.toggle("hidden");
            btn.setAttribute("aria-expanded", isHidden ? "false" : "true");
            const chevron = btn.querySelector(".history-chevron");
            if (chevron) {
                chevron.style.transform = isHidden ? "" : "rotate(180deg)";
            }
        });
    });

    const playerCache = new Map();
    const cwCache = new Map();

    function renderPlayerHistoryHtml(items, scope) {
        if (!items || items.length === 0) {
            return '<div class="text-xs text-[#8b929e] py-1">Žádné ukončené zápasy v tomto období.</div>';
        }

        const rowsHtml = items.map((item) => {
            const title = item.event_type === "CWL" && item.cwl_round
                ? `CWL Kolo ${esc(item.cwl_round)}`
                : esc(item.event_type);

            let badgeHtml = "";
            if (item.is_voluntary) {
                badgeHtml = `<span class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[11px] font-mono bg-sky-950/60 text-sky-300 border border-sky-500/30">OUT · ${esc(item.attacks_used)} odehr. (dobrovolné)</span>`;
            } else if (item.attacks_missed > 0) {
                const excuseBadge = item.is_excused
                    ? `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-amber-950/60 text-amber-300 border border-amber-500/30">Omluveno</span>`
                    : `<span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-rose-950/60 text-rose-300 border border-rose-500/30">Chybí ${esc(item.attacks_missed)}</span>`;
                badgeHtml = `<span class="inline-flex items-center gap-1.5 font-mono text-rose-400 font-semibold">${esc(item.attacks_used)}/${esc(item.attacks_required)}</span> ${excuseBadge}`;
            } else {
                badgeHtml = `<span class="inline-flex items-center gap-1 font-mono text-emerald-400 font-semibold">${esc(item.attacks_used)}/${esc(item.attacks_required)}</span> <span class="text-[10px] text-emerald-400/80">Odehráno</span>`;
            }

            return `
                <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-1.5 py-1.5 border-b border-[#26262e]/70 last:border-b-0 text-xs">
                    <div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 min-w-0">
                        <span class="font-mono text-[11px] text-[#8b929e] tabular-nums">${esc(item.date_display)}</span>
                        <span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-semibold bg-[#0d0d0f] border border-[#26262e] text-[#f3f4f6]">${title}</span>
                        <a href="${esc(item.detail_url)}" class="font-medium text-[#f3f4f6] hover:text-amber-400 transition-colors truncate">vs ${esc(item.opponent_name)}</a>
                        <span class="text-[11px] text-[#8b929e]">(${esc(item.clan_name)})</span>
                    </div>
                    <div class="flex items-center gap-2 flex-shrink-0">
                        ${badgeHtml}
                    </div>
                </div>
            `;
        }).join("");

        const label = scope === "cwl" ? "Historie CWL útoků (ukončená kola)" : "Historie CW útoků (ukončené války)";
        return `
            <div class="space-y-1">
                <div class="text-[10px] font-semibold uppercase tracking-wider text-[#8b929e] pb-1">${label}</div>
                <div>${rowsHtml}</div>
            </div>
        `;
    }

    function renderCwSummaryHtml(data) {
        if (!data || !data.ended) {
            return '<div class="text-xs text-[#8b929e] py-1">Podrobný rozpis je dostupný pouze pro ukončené války.</div>';
        }
        if (!data.items || data.items.length === 0) {
            return '<div class="text-xs text-[#8b929e] py-1">Žádní nasazení hráči.</div>';
        }

        const chips = data.items.map((item) => {
            let statusCls = "border-emerald-500/30 bg-emerald-950/30 text-emerald-300";
            let statusTxt = `${item.attacks_used}/${item.attacks_required}`;
            if (item.is_voluntary) {
                statusCls = "border-sky-500/30 bg-sky-950/30 text-sky-300";
                statusTxt = `OUT ${item.attacks_used}`;
            } else if (item.attacks_missed > 0) {
                statusCls = item.is_excused
                    ? "border-amber-500/30 bg-amber-950/30 text-amber-300"
                    : "border-rose-500/40 bg-rose-950/40 text-rose-300";
                statusTxt = `${item.attacks_used}/${item.attacks_required} (-${item.attacks_missed}${item.is_excused ? ", oml." : ""})`;
            }
            return `
                <a href="/players/${esc(item.clean_tag)}" class="inline-flex items-center gap-1.5 px-2 py-1 rounded border text-[11px] hover:border-amber-400 transition-colors ${statusCls}">
                    <span class="font-medium text-[#f3f4f6]">${esc(item.player_name)}</span>
                    <span class="font-mono font-semibold">${esc(statusTxt)}</span>
                </a>
            `;
        }).join("");

        return `
            <div class="space-y-1.5">
                <div class="text-[10px] font-semibold uppercase tracking-wider text-[#8b929e]">
                    Rozpis útoků (${esc(data.date_display)} · vs ${esc(data.opponent_name)})
                </div>
                <div class="flex flex-wrap gap-1.5">${chips}</div>
            </div>
        `;
    }

    // 2) Tabulkové buňky hráčů (clan_detail.html, stats.html)
    document.querySelectorAll("[data-player-tag][data-history-scope]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            const tr = btn.closest("tr");
            const tbody = tr ? tr.parentElement : null;
            if (!tr || !tbody) return;

            const tag = btn.getAttribute("data-player-tag");
            const scope = btn.getAttribute("data-history-scope") || "all";
            const drawerKey = `${tag}:${scope}`;

            const nextRow = tr.nextElementSibling;
            const isAlreadyOpen = nextRow && nextRow.classList.contains("attack-history-row") && nextRow.getAttribute("data-drawer-key") === drawerKey;

            tbody.querySelectorAll("tr.attack-history-row").forEach((el) => el.remove());
            tbody.querySelectorAll("[data-player-tag][aria-expanded='true']").forEach((b) => b.setAttribute("aria-expanded", "false"));

            if (isAlreadyOpen) return;

            btn.setAttribute("aria-expanded", "true");
            const colCount = tr.children.length || 9;
            const drawerTr = document.createElement("tr");
            drawerTr.className = "attack-history-row no-filter bg-[#0d0d0f]";
            drawerTr.setAttribute("data-drawer-key", drawerKey);
            drawerTr.innerHTML = `<td colspan="${colCount}" class="px-4 py-3 border-t border-b border-[#26262e]"><div class="text-xs text-[#8b929e] font-mono">Načítám historii útoků...</div></td>`;
            tr.after(drawerTr);

            const params = new URLSearchParams({ scope });
            const period = btn.getAttribute("data-period");
            const dateFrom = btn.getAttribute("data-from");
            const dateTo = btn.getAttribute("data-to");
            const clan = btn.getAttribute("data-clan");
            if (period) params.set("period", period);
            if (dateFrom) params.set("from", dateFrom);
            if (dateTo) params.set("to", dateTo);
            if (clan) params.set("clan", clan);

            const url = `/api/players/${encodeURIComponent(tag)}/attack-history?${params.toString()}`;
            try {
                let data = playerCache.get(url);
                if (!data) {
                    const resp = await fetch(url, { headers: { Accept: "application/json" } });
                    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                    data = await resp.json();
                    playerCache.set(url, data);
                }
                if (drawerTr.isConnected) {
                    drawerTr.firstElementChild.innerHTML = renderPlayerHistoryHtml(data.items || [], scope);
                }
            } catch (_) {
                if (drawerTr.isConnected) {
                    drawerTr.firstElementChild.innerHTML = '<div class="text-xs text-rose-400">Nepodařilo se načíst historii útoků.</div>';
                }
            }
        });
    });

    // 3) Tabulkové buňky v přehledu válek (cw_list.html)
    document.querySelectorAll("[data-cw-summary-id]").forEach((btn) => {
        btn.addEventListener("click", async () => {
            const tr = btn.closest("tr");
            const tbody = tr ? tr.parentElement : null;
            if (!tr || !tbody) return;

            const warId = btn.getAttribute("data-cw-summary-id");
            const drawerKey = `cw:${warId}`;
            const nextRow = tr.nextElementSibling;
            const isAlreadyOpen = nextRow && nextRow.classList.contains("attack-history-row") && nextRow.getAttribute("data-drawer-key") === drawerKey;

            tbody.querySelectorAll("tr.attack-history-row").forEach((el) => el.remove());
            tbody.querySelectorAll("[data-cw-summary-id][aria-expanded='true']").forEach((b) => b.setAttribute("aria-expanded", "false"));

            if (isAlreadyOpen) return;

            btn.setAttribute("aria-expanded", "true");
            const colCount = tr.children.length || 9;
            const drawerTr = document.createElement("tr");
            drawerTr.className = "attack-history-row no-filter bg-[#0d0d0f]";
            drawerTr.setAttribute("data-drawer-key", drawerKey);
            drawerTr.innerHTML = `<td colspan="${colCount}" class="px-4 py-3 border-t border-b border-[#26262e]"><div class="text-xs text-[#8b929e] font-mono">Načítám rozpis útoků...</div></td>`;
            tr.after(drawerTr);

            const url = `/api/cw/${encodeURIComponent(warId)}/attack-summary`;
            try {
                let data = cwCache.get(url);
                if (!data) {
                    const resp = await fetch(url, { headers: { Accept: "application/json" } });
                    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                    data = await resp.json();
                    cwCache.set(url, data);
                }
                if (drawerTr.isConnected) {
                    drawerTr.firstElementChild.innerHTML = renderCwSummaryHtml(data);
                }
            } catch (_) {
                if (drawerTr.isConnected) {
                    drawerTr.firstElementChild.innerHTML = '<div class="text-xs text-rose-400">Nepodařilo se načíst rozpis útoků.</div>';
                }
            }
        });
    });
}
