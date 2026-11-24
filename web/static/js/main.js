// Vanilla JS pro Klanovou kroniku Clash of Clans

document.addEventListener("DOMContentLoaded", function () {
    // 1. Mobilní menu toggle
    const mobileMenuBtn = document.getElementById("mobile-menu-btn");
    const mobileMenu = document.getElementById("mobile-menu");
    if (mobileMenuBtn && mobileMenu) {
        mobileMenuBtn.addEventListener("click", function () {
            mobileMenu.classList.toggle("hidden");
        });
    }

    // 2. Klientské řazení tabulek (Table Sort)
    initTableSorting();

    // 3. Živé klientské vyhledávání (Live Search)
    initLiveSearch();

    // 4. Přepínání záložek (Tabs)
    initTabs();
});

/**
 * Porovnání názvů klanů tak, aby byl hlavní klan BLBOUNI vždy na 1. místě,
 * poté BÉČKO BLBOUNI a následně ostatní dle abecedy.
 */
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

/**
 * Inicializuje klientské řazení pro všechny tabulky s atributem [data-sortable].
 */
function initTableSorting() {
    const tables = document.querySelectorAll("table[data-sortable]");

    tables.forEach((table) => {
        const headers = table.querySelectorAll("thead th[data-sort]");
        let currentSortCol = -1;
        let isAscending = true;

        headers.forEach((header, colIndex) => {
            header.classList.add("cursor-pointer", "select-none", "hover:text-amber-400", "transition-colors");
            
            // Přidání vizuálního indikátoru řazení
            if (!header.querySelector(".sort-indicator")) {
                const indicator = document.createElement("span");
                indicator.className = "sort-indicator ml-1 text-xs text-slate-500 inline-block font-mono";
                indicator.textContent = "↕";
                header.appendChild(indicator);
            }

            header.addEventListener("click", () => {
                const tbody = table.querySelector("tbody");
                if (!tbody) return;

                const rows = Array.from(tbody.querySelectorAll("tr"));
                if (rows.length <= 1) return;

                // Určení směru řazení
                if (currentSortCol === colIndex) {
                    isAscending = !isAscending;
                } else {
                    currentSortCol = colIndex;
                    isAscending = true;
                }

                // Aktualizace indikátorů
                headers.forEach((h, idx) => {
                    const ind = h.querySelector(".sort-indicator");
                    if (ind) {
                        if (idx === colIndex) {
                            ind.textContent = isAscending ? "▲" : "▼";
                            ind.className = "sort-indicator ml-1 text-xs text-amber-400 font-bold inline-block font-mono";
                        } else {
                            ind.textContent = "↕";
                            ind.className = "sort-indicator ml-1 text-xs text-slate-600 inline-block font-mono";
                        }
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

                // Přeskupení řádků v DOM
                rows.forEach((row, i) => {
                    tbody.appendChild(row);
                    // Aktualizace indexového sloupce (#), pokud existuje a má třídu .row-index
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
 * Převede text s procenty, mezerami nebo zlomky (18/20) na číslo pro porovnání.
 */
function parseNumeric(str) {
    if (!str || str === "—" || str === "-" || str === "N/A") return -999999999;
    
    // Formát zlomku: např. "18 / 20" nebo "18/20"
    if (str.includes("/") && !str.includes(".")) {
        const parts = str.split("/");
        const num = parseFloat(parts[0].replace(/\s+/g, ""));
        const den = parseFloat(parts[1].replace(/\s+/g, ""));
        if (!isNaN(num) && !isNaN(den) && den > 0) {
            return (num / den) * 100;
        }
        return isNaN(num) ? -999999999 : num;
    }

    // Odstranění mezer (oddělovač tisíců), %, kč apod.
    const clean = str.replace(/%/g, "").replace(/\s+/g, "").replace(/,/g, ".");
    const parsed = parseFloat(clean);
    return isNaN(parsed) ? -999999999 : parsed;
}

/**
 * Inicializuje živé vyhledávání v tabulce.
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
                // Přeskočit prázdné stavové řádky (např. no-data row)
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

            // Zobrazení/skrytí zprávy "Nenalezeny žádné výsledky"
            let noResultRow = tbody.querySelector(".no-results-row");
            if (visibleCount === 0 && terms.length > 0) {
                if (!noResultRow) {
                    noResultRow = document.createElement("tr");
                    noResultRow.className = "no-results-row no-filter";
                    const colCount = table.querySelectorAll("thead th").length || 6;
                    noResultRow.innerHTML = `
                        <td colspan="${colCount}" class="py-6 text-center text-slate-400 text-sm">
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
 * Inicializuje přepínání záložek (tabs).
 */
function initTabs() {
    const tabButtons = document.querySelectorAll("[data-tab-target]");
    if (tabButtons.length === 0) return;

    function activateTab(targetId) {
        // Skrýt všechny obsahy záložek
        const allPanes = document.querySelectorAll(".tab-pane");
        allPanes.forEach((pane) => {
            pane.classList.add("hidden");
        });

        // Deaktivovat všechny tlačítka
        tabButtons.forEach((btn) => {
            btn.classList.remove("border-amber-500", "text-amber-400", "bg-slate-800/80");
            btn.classList.add("border-transparent", "text-slate-400", "hover:text-slate-200", "hover:border-slate-700");
        });

        // Aktivovat vybraný panel a tlačítko
        const targetPane = document.querySelector(targetId);
        if (targetPane) {
            targetPane.classList.remove("hidden");
        }

        const activeBtn = document.querySelector(`[data-tab-target="${targetId}"]`);
        if (activeBtn) {
            activeBtn.classList.remove("border-transparent", "text-slate-400", "hover:border-slate-700");
            activeBtn.classList.add("border-amber-500", "text-amber-400", "bg-slate-800/80");
        }
    }

    tabButtons.forEach((btn) => {
        btn.addEventListener("click", function (e) {
            e.preventDefault();
            const targetId = this.getAttribute("data-tab-target");
            activateTab(targetId);
            // Uložit do URL hashe pro sdílení
            if (history.pushState) {
                history.pushState(null, null, targetId);
            } else {
                location.hash = targetId;
            }
        });
    });

    // Zkontrolovat URL hash při načtení stránky
    if (window.location.hash) {
        const hashTarget = document.querySelector(`[data-tab-target="${window.location.hash}"]`);
        if (hashTarget) {
            activateTab(window.location.hash);
        }
    }
}
