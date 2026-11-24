/**
 * Klanová kronika Clash of Clans — Moderní frontend JS
 * Bez emoji, čisté SVG ikony, rychlé klientské řazení, kopírování do schránky a filtry.
 */

document.addEventListener("DOMContentLoaded", function () {
    initMobileNav();
    initClipboardCopy();
    initTableSorting();
    initLiveSearch();
    initTabs();
    initPlayerFilters();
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
 */
function initClipboardCopy() {
    document.addEventListener("click", function (e) {
        const copyBtn = e.target.closest("[data-copy]");
        if (!copyBtn) return;

        e.preventDefault();
        const textToCopy = copyBtn.getAttribute("data-copy") || copyBtn.textContent.trim();
        if (!textToCopy) return;

        const copySuccess = () => {
            const originalHtml = copyBtn.innerHTML;
            copyBtn.setAttribute("data-original-html", originalHtml);
            
            // Nahrazení ikony/textu za potvrzení
            const badge = copyBtn.querySelector(".copy-feedback");
            if (badge) {
                badge.textContent = "Zkopírováno!";
                badge.classList.remove("opacity-0");
                badge.classList.add("opacity-100");
            } else {
                copyBtn.classList.add("border-emerald-500/50", "text-emerald-400");
                const icon = copyBtn.querySelector("svg");
                if (icon) {
                    icon.innerHTML = '<path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M5 13l4 4L19 7" />';
                }
            }

            setTimeout(() => {
                if (badge) {
                    badge.classList.remove("opacity-100");
                    badge.classList.add("opacity-0");
                } else {
                    copyBtn.classList.remove("border-emerald-500/50", "text-emerald-400");
                    if (copyBtn.getAttribute("data-original-html")) {
                        copyBtn.innerHTML = copyBtn.getAttribute("data-original-html");
                    }
                }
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
 * 3. Klientské řazení tabulek (Table Sort) s čistými SVG indikátory
 */
const SVG_SORT_NEUTRAL = '<svg class="w-3.5 h-3.5 text-zinc-600 inline-block ml-1 transition-transform" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2" d="M7 16V4m0 0L3 8m4-4l4 4m6 0v12m0 0l4-4m-4 4l-4-4"/></svg>';
const SVG_SORT_ASC = '<svg class="w-3.5 h-3.5 text-amber-400 inline-block ml-1 transition-transform" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.25" d="M5 15l7-7 7 7"/></svg>';
const SVG_SORT_DESC = '<svg class="w-3.5 h-3.5 text-amber-400 inline-block ml-1 transition-transform" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path stroke-linecap="round" stroke-linejoin="round" stroke-width="2.25" d="M19 9l-7 7-7-7"/></svg>';

function compareClans(valA, valB) {
    const cleanA = (valA || "").trim().toUpperCase();
    const cleanB = (valB || "").trim().toUpperCase();
    if (cleanA === cleanB) return 0;

    // Hlavní klan BLBOUNI je vždy první
    const isMainA = cleanA === "BLBOUNI";
    const isMainB = cleanB === "BLBOUNI";
    if (isMainA && !isMainB) return -1;
    if (!isMainA && isMainB) return 1;

    // BÉČKO BLBOUNI následuje po hlavním klanu
    const isBeckA = cleanA.includes("BÉČKO") || cleanA.includes("BECKO");
    const isBeckB = cleanB.includes("BÉČKO") || cleanB.includes("BECKO");
    if (isBeckA && !isBeckB) return -1;
    if (!isBeckA && isBeckB) return 1;

    return cleanA.localeCompare(cleanB, "cs", { sensitivity: "base" });
}

function parseNumeric(str) {
    if (!str || str === "—" || str === "-" || str === "N/A") return -999999999;
    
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
        const headers = table.querySelectorAll("thead th[data-sort]");
        let currentSortCol = -1;
        let isAscending = true;

        headers.forEach((header, colIndex) => {
            header.classList.add("cursor-pointer", "select-none", "hover:text-amber-400", "transition-colors");
            
            if (!header.querySelector(".sort-indicator")) {
                const indicator = document.createElement("span");
                indicator.className = "sort-indicator inline-flex items-center";
                indicator.innerHTML = SVG_SORT_NEUTRAL;
                header.appendChild(indicator);
            }

            header.addEventListener("click", () => {
                const tbody = table.querySelector("tbody");
                if (!tbody) return;

                const rows = Array.from(tbody.querySelectorAll("tr:not(.no-filter)"));
                if (rows.length <= 1) return;

                if (currentSortCol === colIndex) {
                    isAscending = !isAscending;
                } else {
                    currentSortCol = colIndex;
                    isAscending = true;
                }

                headers.forEach((h, idx) => {
                    const ind = h.querySelector(".sort-indicator");
                    if (ind) {
                        ind.innerHTML = idx === colIndex ? (isAscending ? SVG_SORT_ASC : SVG_SORT_DESC) : SVG_SORT_NEUTRAL;
                    }
                });

                const sortType = header.getAttribute("data-sort") || "text";

                rows.sort((rowA, rowB) => {
                    const cellA = rowA.children[colIndex];
                    const cellB = rowB.children[colIndex];
                    if (!cellA || !cellB) return 0;

                    const valA = cellA.getAttribute("data-val") || cellA.textContent.trim();
                    const valB = cellB.getAttribute("data-val") || cellB.textContent.trim();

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
                            ? valA.localeCompare(valB, "cs", { sensitivity: "base", numeric: true })
                            : valB.localeCompare(valA, "cs", { sensitivity: "base", numeric: true });
                    }
                });

                rows.forEach((row, i) => {
                    tbody.appendChild(row);
                    const indexCell = row.querySelector(".row-index");
                    if (indexCell) {
                        indexCell.textContent = (i + 1).toString();
                    }
                });
            });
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
            btn.classList.remove("border-amber-400", "text-amber-400", "bg-zinc-800/80");
            btn.classList.add("border-transparent", "text-zinc-400", "hover:text-zinc-200", "hover:border-zinc-700");
        });

        const targetPane = document.querySelector(targetId);
        if (targetPane) {
            targetPane.classList.remove("hidden");
        }

        const activeBtn = document.querySelector(`[data-tab-target="${targetId}"]`);
        if (activeBtn) {
            activeBtn.classList.remove("border-transparent", "text-zinc-400", "hover:border-zinc-700");
            activeBtn.classList.add("border-amber-400", "text-amber-400", "bg-zinc-800/80");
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

    if (window.location.hash) {
        const hashTarget = document.querySelector(`[data-tab-target="${window.location.hash}"]`);
        if (hashTarget) {
            activateTab(window.location.hash);
        }
    }
}
