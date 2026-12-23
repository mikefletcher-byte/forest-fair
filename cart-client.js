/* Guest drafts stay on this device. Account carts are rendered from API snapshots. */
const CART_GUEST_KEY = "forestfair_guest_cart_v1";
const CART_MAX_GRAMS = 100000;
let guestDraft = readGuestCart();
let cartAccount = ForestFairAuth.isSignedIn() ? "restoring" : null;
let cartEpoch = 0;
let cartSnapshot = null;
let cartTask = null;
let cartMessage = "";
let orderSubmitting = false;
let cartDialogOpener = null;

function readGuestCart() {
    try {
        const draft = JSON.parse(localStorage.getItem(CART_GUEST_KEY));
        if (draft && typeof draft.id === "string" && draft.items && typeof draft.items === "object") {
            const items = Object.fromEntries(Object.entries(draft.items).filter(([id, grams]) =>
                /^[a-z0-9_]{1,64}$/.test(id) && Number.isInteger(grams) && grams > 0 && grams <= CART_MAX_GRAMS));
            return { id: draft.id, items };
        }
    } catch (_) {
        // Some embedded browsers disable local storage.
    }
    return { id: null, items: {} };
}

function makeCartDraftId() {
    if (typeof crypto.randomUUID === "function") return crypto.randomUUID();
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    bytes[6] = (bytes[6] & 15) | 64;
    bytes[8] = (bytes[8] & 63) | 128;
    const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, "0")).join("");
    return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16),
        hex.slice(16, 20), hex.slice(20)].join("-");
}

function saveGuestCart(items) {
    guestDraft = { id: makeCartDraftId(), items };
    try {
        localStorage.setItem(CART_GUEST_KEY, JSON.stringify(guestDraft));
        cartMessage = "";
    } catch (_) {
        cartMessage = "Браузер ограничил сохранение корзины. Она доступна в этой вкладке.";
    }
}

function renderCartState() {
    cartGrams = cartAccount
        ? Object.fromEntries((cartSnapshot?.items || []).map(line => [line.id, line.grams]))
        : { ...guestDraft.items };
    renderCatalog();
}

function setCartAccount(user, mergeGuest = true) {
    const next = user ? String(user.user_id) : null;
    if (cartAccount === next) return;
    cartEpoch += 1;
    cartAccount = next;
    cartSnapshot = null;
    cartTask = null;
    cartMessage = "";
    openPicker = {};
    document.getElementById("checkoutModal").style.display = "none";
    document.getElementById("orderSuccessSummary").textContent = "";
    document.getElementById("orderSuccessModal").style.display = "none";
    for (const id of ["orderName", "orderPhone", "orderCity", "orderStreet", "orderHouse", "orderComment"]) {
        document.getElementById(id).value = "";
    }
    renderCartState();
    if (next !== null) {
        if (mergeGuest) refreshCart();
        else syncCart("/api/cart");
    }
}

function cartRequest(path, body) {
    return ForestFairAuth.request(path, body === undefined ? {} : {
        method: "POST",
        body: JSON.stringify(body)
    });
}

function syncCart(path, body) {
    if (cartTask) return cartTask;
    const epoch = cartEpoch;
    const draftId = path === "/api/cart/merge" ? body.draft_id : null;
    cartMessage = "";
    cartTask = (async () => {
        try {
            const result = await cartRequest(path, body);
            if (epoch !== cartEpoch) return false;
            cartSnapshot = result.cart;
            if (draftId && guestDraft.id === draftId) {
                try {
                    const stored = readGuestCart();
                    if (stored.id === draftId) localStorage.removeItem(CART_GUEST_KEY);
                    guestDraft = stored.id && stored.id !== draftId ? stored : { id: null, items: {} };
                } catch (_) {
                    guestDraft = { id: null, items: {} };
                }
            }
            if (result.skipped?.length) cartMessage = "Снятые с продажи товары из гостевой корзины пропущены.";
            return true;
        } catch (error) {
            if (epoch !== cartEpoch) return false;
            if (!ForestFairAuth.isSignedIn()) {
                setAuthUi(null);
                openAuthModal();
                return false;
            }
            if (error.cart) cartSnapshot = error.cart;
            cartMessage = error.message;
            return false;
        } finally {
            if (epoch === cartEpoch) {
                cartTask = null;
                renderCartState();
            }
        }
    })();
    renderCartPanel();
    return cartTask;
}

function refreshCart() {
    if (!cartAccount || cartAccount === "restoring") return Promise.resolve(false);
    if (guestDraft.id && Object.keys(guestDraft.items).length) {
        return syncCart("/api/cart/merge", { draft_id: guestDraft.id, items: guestDraft.items });
    }
    return syncCart("/api/cart");
}

async function changeCart(id, grams) {
    if (cartTask || orderSubmitting) return false;
    if (id && grams) {
        const product = getProductById(id);
        if (!product || product.available === false) return false;
    }
    const change = id ? { id, grams } : { clear: true };
    if (cartAccount) {
        if (!cartSnapshot) {
            refreshCart();
            return false;
        }
        const ok = await syncCart("/api/cart", { ...change, revision: cartSnapshot.revision });
        if (!ok) openCart(false);
        return ok;
    }
    const items = id ? { ...guestDraft.items } : {};
    if (id && grams) items[id] = grams;
    if (id && !grams) delete items[id];
    saveGuestCart(items);
    renderCartState();
    return true;
}

function cartLines() {
    if (cartAccount) return cartSnapshot?.items || [];
    return Object.entries(cartGrams).map(([id, grams]) => {
        const product = getProductById(id);
        const available = !!product && product.available !== false && grams >= product.minGrams;
        return { ...product, id, grams, available, subtotal: available ? calcItemPrice(product, grams) : null };
    });
}

function cartMoney(amount) {
    return Number(amount).toLocaleString("ru-RU") + " ₽";
}

function cartElement(tag, className, text) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (text !== undefined) element.textContent = text;
    return element;
}

function cartButton(text, className, action) {
    const button = cartElement("button", className, text);
    button.type = "button";
    button.onclick = action;
    return button;
}

function renderCartPanel() {
    const dialog = document.getElementById("cartDialog");
    const lines = cartLines();
    const unavailable = lines.some(line => !line.available);
    const busy = !!cartTask || orderSubmitting || cartAccount === "restoring";
    const count = document.getElementById("cartBadge");
    count.textContent = lines.length;
    for (const badge of document.querySelectorAll("[data-cart-count]")) {
        if (badge.textContent !== String(lines.length)) {
            badge.textContent = lines.length;
            badge.classList.add("count-updated");
            badge.addEventListener("animationend", () => badge.classList.remove("count-updated"), {once: true});
        }
        badge.parentElement.setAttribute("aria-label", "Корзина, позиций: " + lines.length);
    }
    document.getElementById("cartOpenBtn").setAttribute("aria-label", "Корзина, позиций: " + lines.length);
    if (!dialog.hasAttribute("open")) return;

    const list = document.getElementById("cartItems");
    const status = document.getElementById("cartStatus");
    const note = cartMessage || (busy ? "Обновляем корзину…" :
        unavailable ? "Измените вес или удалите недоступные позиции." : "");
    status.textContent = note;
    status.hidden = !note;
    document.getElementById("cartRetryBtn").hidden = !cartAccount || !cartMessage || busy;
    list.replaceChildren();
    if (!lines.length && !busy && (!cartAccount || cartSnapshot)) {
        list.append(cartElement("li", "cart-empty", "Корзина пока пуста"));
    }
    for (const line of lines) {
        const product = getProductById(line.id);
        const row = cartElement("li", "cart-line");
        if (product?.img) {
            const photo = cartElement("img", "cart-photo");
            photo.src = product.img;
            photo.alt = "";
            row.append(photo);
        }
        const description = cartElement("div", "cart-description");
        const title = line.title || product?.title || line.id;
        description.append(cartElement("strong", null, title));
        const meta = line.available
            ? cartMoney(line.basePrice) + " / " + formatWeightLabel(line.baseGrams)
            : (product?.available === false ? "Нет в наличии" : "Позиция недоступна с выбранным весом");
        description.append(cartElement("div", "cart-meta", meta));
        const controls = cartElement("form", "cart-line-controls");
        const weight = cartElement("input", "form-input cart-weight");
        weight.type = "number";
        weight.inputMode = "numeric";
        weight.min = line.minGrams || 1;
        weight.max = CART_MAX_GRAMS;
        weight.step = 1;
        weight.required = true;
        weight.value = line.grams;
        weight.disabled = busy || !line.minGrams || (line.available === false && line.grams >= line.minGrams);
        weight.setAttribute("aria-label", title + ", вес в граммах");
        const save = cartElement("button", "modal-back-btn", "Сохранить");
        save.type = "submit";
        save.disabled = weight.disabled;
        controls.onsubmit = event => {
            event.preventDefault();
            changeCart(line.id, weight.valueAsNumber);
        };
        const remove = cartButton("Удалить", "cart-text-btn", () => changeCart(line.id, 0));
        remove.disabled = busy;
        remove.setAttribute("aria-label", "Удалить: " + title);
        controls.append(weight, cartElement("span", null, "г"), save, remove);
        description.append(controls);
        row.append(description, cartElement("strong", "cart-line-sum",
            line.subtotal === null ? "—" : cartMoney(line.subtotal)));
        list.append(row);
    }

    document.getElementById("cartDialogTotal").textContent = cartMoney(getCartTotals().goodsSum);
    const clear = document.getElementById("cartClearBtn");
    clear.hidden = !lines.length;
    clear.disabled = busy;
    document.getElementById("cartCheckoutBtn").disabled = busy || unavailable || !lines.length;
}

function openCart(refresh = true) {
    const dialog = document.getElementById("cartDialog");
    if (!dialog.hasAttribute("open")) {
        if (typeof dialog.showModal === "function") {
            dialog.showModal();
        } else {
            cartDialogOpener = document.activeElement;
            dialog.setAttribute("data-fallback", "");
            dialog.setAttribute("role", "dialog");
            dialog.setAttribute("aria-modal", "true");
            dialog.setAttribute("open", "");
            dialog.querySelector("button").focus();
        }
    }
    renderCartPanel();
    if (refresh) refreshCart();
}

function closeCart() {
    const dialog = document.getElementById("cartDialog");
    if (!dialog.hasAttribute("open")) return;
    if (typeof dialog.close === "function") {
        dialog.close();
    } else {
        dialog.removeAttribute("open");
        if (cartDialogOpener) cartDialogOpener.focus();
        cartDialogOpener = null;
    }
}

async function openCheckoutModal() {
    if (cartLines().some(line => !line.available)) { openCart(false); return; }
    closeCart();
    if (!cartAccount && !ForestFairAuth.isSignedIn()) {
        window.ffPendingCheckout = true;
        openAuthModal();
        return;
    }
    const epoch = cartEpoch;
    const ready = await refreshCart();
    if (epoch !== cartEpoch) return;
    if (!ready || !cartSnapshot?.items.length || cartSnapshot.items.some(line => !line.available)) {
        openCart(false);
        return;
    }
    document.getElementById("checkoutModal").style.display = "flex";
    updateModalSummary();
}

async function submitFinalOrder() {
    if (orderSubmitting || !cartSnapshot) return;
    if (!cartSnapshot.items.length || cartSnapshot.items.some(line => !line.available)) {
        closeCheckoutModal();
        return;
    }
    const field = id => document.getElementById(id).value.trim();
    const customerName = field("orderName") || "Гость приложения";
    const phone = field("orderPhone");
    const city = field("orderCity");
    if (!phone || (selectedDeliveryMethod === "courier" && !city)) {
        alert(!phone ? "Укажите контактный телефон." : "Укажите город для доставки.");
        document.getElementById(!phone ? "orderPhone" : "orderCity").focus();
        return;
    }
    const street = field("orderStreet");
    const house = field("orderHouse");
    const epoch = cartEpoch;
    const button = document.getElementById("submitOrderBtn");
    const readyLabel = Array.from(button.childNodes);
    button.disabled = true;
    button.textContent = "Отправляем заказ…";
    orderSubmitting = true;
    try {
        const data = await cartRequest("/api/order", {
            revision: cartSnapshot.revision,
            quote: cartSnapshot.quote,
            customer_name: customerName,
            source: getTelegramWebApp()?.initData ? "Telegram Mini App" : (isStandalone ? "PWA" : "Веб-витрина"),
            promo: promoApplied ? "FOREST10" : null,
            delivery: selectedDeliveryMethod,
            address: city + (street ? ", ул. " + street : "") + (house ? ", д. " + house : ""),
            phone,
            payment_method: selectedPaymentMethod,
            comment: field("orderComment")
        });
        if (epoch !== cartEpoch) return;
        cartSnapshot = data.cart;
        document.getElementById("checkoutModal").style.display = "none";
        openPicker = {};
        renderCartState();
        const order = data.order;
        const summary = document.getElementById("orderSuccessSummary");
        summary.textContent = "Спасибо, " + order.customer_name + "! Заказ №" + order.order_id
            + " на сумму " + cartMoney(order.total) + " принят. Мы свяжемся с вами по номеру " + order.phone
            + ". Статус заказа и трек-номер появятся в разделе «Мои заказы и статус».";
        document.getElementById("orderSuccessModal").style.display = "flex";
    } catch (error) {
        if (epoch !== cartEpoch) return;
        if (!ForestFairAuth.isSignedIn()) {
            setAuthUi(null);
            openAuthModal();
        } else if (error.cart) {
            cartSnapshot = error.cart;
            cartMessage = error.message;
            renderCartState();
            closeCheckoutModal();
        } else {
            alert(error.message);
        }
    } finally {
        orderSubmitting = false;
        button.disabled = false;
        button.replaceChildren(...readyLabel);
        renderCartPanel();
    }
}

window.addEventListener("storage", event => {
    if (event.key === CART_GUEST_KEY || event.key === null) {
        guestDraft = readGuestCart();
        if (!cartAccount) renderCartState();
    }
});
document.addEventListener("keydown", event => {
    const dialog = document.getElementById("cartDialog");
    if (!dialog.matches("[data-fallback][open]")) return;
    if (event.key === "Escape") {
        event.preventDefault();
        closeCart();
    } else if (event.key === "Tab") {
        const buttons = Array.from(dialog.querySelectorAll("button:not(:disabled), input:not(:disabled)"))
            .filter(control => control.getClientRects().length);
        const first = buttons[0];
        const last = buttons[buttons.length - 1];
        const active = document.activeElement;
        if (first && (!dialog.contains(active) || active === (event.shiftKey ? first : last))) {
            event.preventDefault();
            (event.shiftKey ? last : first).focus();
        }
    }
});

window.addEventListener("focus", () => {
    if (!orderSubmitting && !document.getElementById("cartDialog").hasAttribute("open")
            && document.getElementById("checkoutModal").style.display !== "flex"
            && !Object.values(openPicker).some(Boolean)) refreshCart();
});
