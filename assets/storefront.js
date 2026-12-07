/* Presentation helpers for the existing storefront actions. */
function forestIcon(name) {
    return '<svg class="ff-icon" aria-hidden="true" focusable="false"><use href="./assets/icons/forest.svg#' + name + '"></use></svg>';
}

function goToSection(id) {
    const target = document.getElementById(id);
    const smooth = !window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (id === "home") window.scrollTo({top: 0, behavior: smooth ? "smooth" : "auto"});
    else {
        target.scrollIntoView({block: "start", behavior: smooth ? "smooth" : "auto"});
        target.focus({preventScroll: true});
    }
}

function openContactSheet(menu) {
    document.getElementById("sheetTitle").textContent = menu ? "Меню Forest Fair" : "Связаться с нами";
    document.getElementById("sheetSections").hidden = !menu;
    document.getElementById("contactSheet").style.display = "flex";
}
function closeContactSheet() {
    document.getElementById("contactSheet").style.display = "none";
}

(() => {
    const avitoProfile = ""; // Set the confirmed public profile URL to enable all three placements.
    const grid = document.querySelector(".contacts-grid");
    if (avitoProfile) {
        const link = document.createElement("a");
        link.href = avitoProfile;
        link.className = "contact-card-link";
        link.dataset.short = "Авито";
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.innerHTML = '<img src="./assets/icons/avito.svg" alt="" class="ff-icon brand-icon avito-mark"><span>Авито<small class="contact-sub">Объявления Forest Fair</small></span>';
        grid.append(link);
    }
    const rail = document.querySelector(".contact-rail");
    const toggle = document.getElementById("railToggle");
    for (const link of grid.querySelectorAll("a")) {
        const compact = link.cloneNode(true);
        compact.className = "";
        compact.lastElementChild.textContent = link.dataset.short;
        compact.setAttribute("aria-label", link.dataset.short);
        document.getElementById("sheetLinks").append(compact);
        if (link.dataset.short !== "Менеджер") {
            document.getElementById("railLinks").append(compact.cloneNode(true));
        }
    }
    let pinned = false;
    function setRail(open) {
        rail.classList.toggle("is-open", open);
        toggle.setAttribute("aria-expanded", String(open));
        toggle.setAttribute("aria-label", open ? "Свернуть контакты" : "Развернуть контакты");
    }
    toggle.addEventListener("click", () => { pinned = !pinned; setRail(pinned); });
    rail.addEventListener("mouseenter", () => setRail(true));
    rail.addEventListener("mouseleave", () => setRail(pinned || rail.contains(document.activeElement)));
    rail.addEventListener("focusin", () => setRail(true));
    rail.addEventListener("focusout", event => { if (!rail.contains(event.relatedTarget)) setRail(pinned); });
    document.addEventListener("pointerdown", event => {
        if (!rail.contains(event.target)) { pinned = false; setRail(false); }
    });

    document.addEventListener("click", event => {
        const link = event.target.closest("a[target='_blank']");
        if (!link || event.defaultPrevented || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
        const app = typeof getTelegramWebApp === "function" && getTelegramWebApp();
        if (!app || !app.platform || app.platform === "unknown" || link.protocol !== "https:") return;
        const method = link.hostname === "t.me" && app.openTelegramLink ? "openTelegramLink" : "openLink";
        if (typeof app[method] === "function") {
            try { app[method](link.href); event.preventDefault(); } catch (_) { /* Keep the native https link. */ }
        }
    });

    const modals = [...document.querySelectorAll(".modal-overlay")];
    const dialog = document.getElementById("cartDialog");
    const dock = document.querySelector(".mobile-dock");
    const screens = {cartDialog:"cart", checkoutModal:"cart", myOrdersModal:"orders", authModal:"profile", orderSuccessModal:"orders"};
    const closeActions = {
        authModal: () => closeAuthModal(), myOrdersModal: () => closeMyOrdersModal(),
        pwaModal: () => closePwaModal(), checkoutModal: () => closeCheckoutModal(),
        orderSuccessModal: () => closeSuccessModal(), contactSheet: closeContactSheet
    };
    let activeModal = null;
    let opener = null;
    let currentScreen = "";
    function updateDock() {
        const atCatalog = document.getElementById("catalogGrid").getBoundingClientRect().top <= 90;
        const screen = (activeModal && screens[activeModal.id]) || (atCatalog ? "catalog" : "home");
        if (screen === currentScreen) return;
        currentScreen = screen;
        for (const button of dock.querySelectorAll("button")) {
            if (button.dataset.screen === screen) button.setAttribute("aria-current", "page");
            else button.removeAttribute("aria-current");
        }
    }
    function controls(modal) {
        return [...modal.querySelectorAll("button:not(:disabled),input:not(:disabled),a[href]")].filter(el => el.getClientRects().length);
    }
    function syncModal() {
        const next = dialog.hasAttribute("open") ? dialog : modals.find(el => el.style.display === "flex");
        if (next !== activeModal) {
            if (next && !activeModal) opener = document.activeElement;
            activeModal = next;
            document.body.classList.toggle("overlay-open", !!next);
            if (next && next !== dialog) {
                const title = next.querySelector(".modal-title");
                title.tabIndex = -1;
                title.focus({preventScroll: true});
            }
            if (!next && opener && opener.isConnected) opener.focus({preventScroll: true});
        }
        updateDock();
    }
    const observer = new MutationObserver(syncModal);
    for (const modal of modals) {
        modal.setAttribute("role", "dialog");
        modal.setAttribute("aria-modal", "true");
        const title = modal.querySelector(".modal-title");
        if (!title.id) title.id = modal.id + "Heading";
        modal.setAttribute("aria-labelledby", title.id);
        observer.observe(modal, {attributes:true, attributeFilter:["style"]});
    }
    observer.observe(dialog, {attributes:true, attributeFilter:["open"]});
    document.addEventListener("keydown", event => {
        if (event.key === "Escape" && rail.classList.contains("is-open")) {
            pinned = false; setRail(false);
        }
        if (!activeModal || activeModal === dialog) return;
        if (event.key === "Escape") { event.preventDefault(); closeActions[activeModal.id]?.(); }
        if (event.key !== "Tab") return;
        const elements = controls(activeModal);
        const first = elements[0], last = elements[elements.length - 1];
        if (event.shiftKey && (document.activeElement === first || !elements.includes(document.activeElement))) { event.preventDefault(); last.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    });
    let activeCard = null;

    function isMobileMode() {
        return window.matchMedia("(max-width: 768px)").matches ||
               window.matchMedia("(pointer: coarse)").matches ||
               !window.matchMedia("(hover: hover)").matches;
    }

    function collapseCard(card) {
        if (!card || card.classList.contains("editing")) return;
        card.classList.remove("expanded", "active");
        const btn = card.querySelector(".card-title");
        if (btn) btn.setAttribute("aria-expanded", "false");
    }

    function expandCard(card) {
        if (!card) return;
        card.classList.add("expanded", "active");
        const btn = card.querySelector(".card-title");
        if (btn) btn.setAttribute("aria-expanded", "true");
    }

    function collapseOtherCards(keepCard) {
        const grid = document.getElementById("catalogGrid");
        if (!grid) return;
        const allCards = grid.querySelectorAll(".card");
        for (const c of allCards) {
            if (c !== keepCard) collapseCard(c);
        }
    }

    function updateScrollCards() {
        if (!isMobileMode()) return;
        const grid = document.getElementById("catalogGrid");
        if (!grid) return;
        const cards = Array.from(grid.querySelectorAll(".card"));
        if (!cards.length) return;

        const gridRect = grid.getBoundingClientRect();
        if (gridRect.bottom < 80 || gridRect.top > window.innerHeight - 80) {
            if (activeCard && !activeCard.classList.contains("editing")) {
                collapseCard(activeCard);
                activeCard = null;
            }
            return;
        }

        const focalY = window.innerHeight * 0.45;
        let bestCard = null;
        let bestDist = Infinity;

        for (const card of cards) {
            const rect = card.getBoundingClientRect();
            if (rect.bottom < 60 || rect.top > window.innerHeight - 60) continue;
            const cardCenter = rect.top + rect.height / 2;
            const dist = Math.abs(cardCenter - focalY);
            if (dist < bestDist) {
                bestDist = dist;
                bestCard = card;
            }
        }

        if (!bestCard) return;

        if (activeCard && activeCard !== bestCard && cards.includes(activeCard)) {
            const curRect = activeCard.getBoundingClientRect();
            const curCenter = curRect.top + curRect.height / 2;
            const curDist = Math.abs(curCenter - focalY);
            if (curDist < window.innerHeight * 0.35 && bestDist >= curDist - 45) {
                return;
            }
        }

        if (bestCard !== activeCard) {
            if (activeCard && !activeCard.classList.contains("editing")) {
                collapseCard(activeCard);
            }
            activeCard = bestCard;
            expandCard(bestCard);
        }
    }

    function setupCardInteractions(card) {
        if (!card || card._interactionsBound) return;
        card._interactionsBound = true;

        card.addEventListener("mouseenter", () => {
            if (isMobileMode()) return;
            collapseOtherCards(card);
            expandCard(card);
            activeCard = card;
        });

        card.addEventListener("mouseleave", () => {
            if (isMobileMode()) return;
            collapseCard(card);
            if (activeCard === card) activeCard = null;
        });
    }

    function setupAllCards() {
        const grid = document.getElementById("catalogGrid");
        if (!grid) return;
        const cards = grid.querySelectorAll(".card");
        for (const card of cards) {
            setupCardInteractions(card);
        }
        if (isMobileMode()) {
            updateScrollCards();
        }
    }

    function handleModeOrResizeChange() {
        if (!isMobileMode()) {
            const grid = document.getElementById("catalogGrid");
            if (!grid) return;
            const cards = grid.querySelectorAll(".card");
            for (const c of cards) {
                if (!c.classList.contains("editing") && !c.matches(":hover")) {
                    collapseCard(c);
                    if (activeCard === c) activeCard = null;
                }
            }
        } else {
            updateScrollCards();
        }
    }

    window.addEventListener("resize", handleModeOrResizeChange, {passive: true});
    try {
        const mqls = [
            window.matchMedia("(max-width: 768px)"),
            window.matchMedia("(pointer: coarse)"),
            window.matchMedia("(hover: hover)")
        ];
        for (const mql of mqls) {
            if (mql && mql.addEventListener) {
                mql.addEventListener("change", handleModeOrResizeChange);
            }
        }
    } catch (_) {}

    window.StorefrontCards = {
        setupCard: setupCardInteractions,
        setupAll: setupAllCards,
        updateScroll: updateScrollCards,
        getActive: () => activeCard,
        setActive: (c) => {
            collapseOtherCards(c);
            if (c) expandCard(c);
            activeCard = c;
        },
        collapseAll: () => {
            collapseOtherCards(null);
            activeCard = null;
        }
    };

    let pending = false;
    window.addEventListener("scroll", () => {
        if (pending) return;
        pending = true;
        requestAnimationFrame(() => {
            pending = false;
            updateDock();
            updateScrollCards();
        });
    }, {passive:true});
    function keyboardState() {
        document.body.classList.toggle("keyboard-open", document.activeElement?.matches("input,textarea") &&
            (!window.visualViewport || window.visualViewport.height < window.innerHeight - 80 || window.matchMedia("(pointer:coarse)").matches));
    }
    document.addEventListener("focusin", keyboardState);
    document.addEventListener("focusout", () => requestAnimationFrame(keyboardState));
    window.visualViewport?.addEventListener("resize", keyboardState);
    updateDock();
})();
