/* Forest Fair PWA authentication client.
 * Primary authorization is managed via secure HttpOnly session cookies (forestfair_session).
 * The primary session authorization token is never stored in browser storage (sessionStorage/localStorage).
 * Session metadata (user profile, CSRF token) is kept in sessionStorage:
 * it survives reloads in this tab, but is cleared when the tab/window session ends.
 */
(() => {
  "use strict";

  const DEFAULT_API_BASE = "https://api.forest-fair.ru";
  function getApiBase() {
    try {
      if (typeof window !== "undefined" && window.FOREST_FAIR_API_BASE) {
        return window.FOREST_FAIR_API_BASE;
      }
    } catch (_) {}
    return DEFAULT_API_BASE;
  }
  const TOKEN_KEY = "forestfair_session_token";
  const SESSION_KEY = "forestfair_session_meta";
  const CSRF_KEY = "forestfair_csrf_token";

  function readToken() {
    return null;
  }

  function readCsrfToken() {
    try {
      return window.sessionStorage.getItem(CSRF_KEY);
    } catch (_) {
      return null;
    }
  }

  function readSessionMeta() {
    try {
      const raw = window.sessionStorage.getItem(SESSION_KEY);
      return raw ? JSON.parse(raw) : null;
    } catch (_) {
      return null;
    }
  }

  function isSignedIn() {
    const meta = readSessionMeta();
    return Boolean(meta && meta.user);
  }

  function saveSession(data) {
    if (!data) return;
    try {
      window.sessionStorage.removeItem(TOKEN_KEY);
    } catch (_) {}
    if (typeof data.csrf_token === "string" && data.csrf_token) {
      try { window.sessionStorage.setItem(CSRF_KEY, data.csrf_token); } catch (_) {}
    }
    if (data.user) {
      try {
        window.sessionStorage.setItem(SESSION_KEY, JSON.stringify({
          expires_at: data.expires_at,
          user: data.user,
          session_id: data.session_id
        }));
      } catch (_) {}
    }
    window.dispatchEvent(new Event("forestfair:session-changed"));
  }

  function clearSession() {
    const hadSession = isSignedIn();
    try {
      window.sessionStorage.removeItem(TOKEN_KEY);
      window.sessionStorage.removeItem(SESSION_KEY);
      window.sessionStorage.removeItem(CSRF_KEY);
    } catch (_) {
      // Storage may be unavailable in restricted browser contexts.
    }
    if (hadSession) window.dispatchEvent(new Event("forestfair:session-ended"));
  }

  async function request(path, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set("Accept", "application/json");
    if (options.body !== undefined) headers.set("Content-Type", "application/json");
    const csrf = readCsrfToken();
    const method = (options.method || "GET").toUpperCase();
    if (csrf && ["POST", "PUT", "DELETE", "PATCH"].includes(method)) {
      headers.set("X-CSRF-Token", csrf);
    }

    let response;
    try {
      response = await fetch(getApiBase() + path, {
        ...options,
        headers,
        cache: "no-store",
        credentials: "include"
      });
    } catch (_) {
      throw new Error("Не удалось связаться с сервером Forest Fair. Попробуйте ещё раз.");
    }

    let payload;
    try {
      payload = await response.json();
    } catch (_) {
      throw new Error("Сервер вернул некорректный ответ.");
    }

    if (payload && typeof payload.csrf_token === "string" && payload.csrf_token) {
      try { window.sessionStorage.setItem(CSRF_KEY, payload.csrf_token); } catch (_) {}
    }

    if (!response.ok || payload.ok !== true) {
      if (response.status === 401) clearSession();
      const messages = {
        telegram_auth_failed: "Не удалось подтвердить вход через Telegram. Откройте витрину заново из Telegram.",
        telegram_auth_unavailable: "Вход через Telegram временно недоступен.",
        email_auth_unavailable: "Вход по электронной почте временно недоступен.",
        email_delivery_unavailable: "Не удалось отправить письмо. Попробуйте ещё раз позже.",
        email_code_rate_limited: "Повторно запросить код можно через указанное время.",
        email_code_invalid_or_expired: "Код неверный или срок его действия истёк.",
        yandex_reauth_required: "Для привязки Яндекс ID снова войдите в свой аккаунт Forest Fair и повторите действие.",
        invalid_email: "Проверьте адрес электронной почты.",
        unauthorized: "Сессия завершена. Войдите снова.",
        cart_changed: "Корзина изменилась в другой вкладке или на другом устройстве. Проверьте обновлённый список.",
        cart_price_changed: "Цены изменились. Проверьте сумму перед подтверждением заказа.",
        cart_unavailable: "Не удалось загрузить или сохранить корзину. Попробуйте ещё раз.",
        item_unavailable: "Товар недоступен. Измените вес или удалите позицию из корзины.",
        cart_empty: "Корзина пуста.",
        invalid_cart_weight: "Проверьте вес товара.",
        invalid_order: "Проверьте контактные данные и условия доставки.",
        order_unavailable: "Не удалось подтвердить заказ. Повторите отправку.",
        checkout_refresh_required: "Витрина обновилась. Перезагрузите страницу перед оформлением."
      };
      const error = new Error(messages[payload.error] || "Ошибка авторизации. Попробуйте ещё раз.");
      error.code = payload.error || "";
      error.cart = payload.cart;
      error.retryAfter = Number(payload.retry_after) || 0;
      throw error;
    }
    return payload;
  }

  function startTelegramOIDC() {
    window.location.assign(getApiBase() + "/api/auth/telegram/oidc/start");
  }

  function startVK() {
    window.location.assign(getApiBase() + "/api/auth/vk/start");
  }

  async function yandexLoginAvailable() {
    try { return (await request("/api/auth/yandex/status")).enabled === true; }
    catch (_) { return false; }
  }

  async function startYandex(link = false) {
    if (!link) {
      window.location.assign(getApiBase() + "/api/auth/yandex/start");
      return;
    }
    const data = await request("/api/auth/yandex/link", { method: "POST" });
    const target = new URL(data.url);
    if (target.origin !== "https://oauth.yandex.ru" || target.pathname !== "/authorize")
      throw new Error("Некорректный адрес входа.");
    window.location.assign(target.href);
  }

  async function completeTelegramOIDCRedirect() {
    const params = new URLSearchParams(window.location.hash.slice(1));
    const telegramTicket = params.get("telegram_oidc_ticket");
    const vkTicket = params.get("vk_ticket");
    const yandexTicket = params.get("yandex_ticket");
    const yandexError = params.get("yandex_error");
    const yandexLinked = params.get("yandex_linked") === "1";
    const ticket = telegramTicket || vkTicket || yandexTicket;
    const vkError = params.get("vk_error");
    const error = params.get("telegram_oidc_error") || vkError;
    if (!ticket && !error && !yandexError && !yandexLinked) return null;

    const clearRedirectFragment = () => {
      window.history.replaceState(
        null,
        document.title,
        window.location.pathname + window.location.search
      );
    };

    if (yandexError || yandexLinked || yandexTicket) {
      clearRedirectFragment();
      if ([yandexError, yandexLinked, yandexTicket].filter(Boolean).length !== 1 || telegramTicket || vkTicket || error)
        throw new Error("Некорректный результат входа через Яндекс ID.");
      if (yandexError) {
        const messages = {
          access_denied: "Вход через Яндекс ID отменён.",
          identity_conflict: "Этот Яндекс ID уже привязан к другому аккаунту Forest Fair.",
          temporarily_unavailable: "Вход через Яндекс ID временно недоступен."
        };
        throw new Error(messages[yandexError] || "Не удалось подтвердить вход через Яндекс ID.");
      }
      if (yandexLinked) {
        const data = await request("/api/auth/me");
        if (!data.user || !Array.isArray(data.user.providers) || !data.user.providers.includes("yandex")) throw new Error("Не удалось проверить привязку Яндекс ID.");
        saveSession(data);
        return data.user;
      }
    }

    if (vkError) {
      clearRedirectFragment();
      const messages = {
        access_denied: "\u0412\u0445\u043e\u0434 \u0447\u0435\u0440\u0435\u0437 VK ID \u043e\u0442\u043c\u0435\u043d\u0451\u043d.",
        identity_conflict: "\u042d\u0442\u043e\u0442 VK ID \u0443\u0436\u0435 \u043f\u0440\u0438\u0432\u044f\u0437\u0430\u043d \u043a \u0434\u0440\u0443\u0433\u043e\u043c\u0443 \u0430\u043a\u043a\u0430\u0443\u043d\u0442\u0443 Forest Fair.",
        account_unavailable: "\u0410\u043a\u043a\u0430\u0443\u043d\u0442 Forest Fair \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d.",
        login_failed: "\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u0432\u043e\u0439\u0442\u0438 \u0447\u0435\u0440\u0435\u0437 VK ID. \u041f\u043e\u0432\u0442\u043e\u0440\u0438\u0442\u0435 \u043f\u043e\u043f\u044b\u0442\u043a\u0443.",
        temporarily_unavailable: "\u0412\u0445\u043e\u0434 \u0447\u0435\u0440\u0435\u0437 VK ID \u0432\u0440\u0435\u043c\u0435\u043d\u043d\u043e \u043d\u0435\u0434\u043e\u0441\u0442\u0443\u043f\u0435\u043d."
      };
      throw new Error(messages[vkError] || "\u041d\u0435 \u0443\u0434\u0430\u043b\u043e\u0441\u044c \u0437\u0430\u0432\u0435\u0440\u0448\u0438\u0442\u044c \u0432\u0445\u043e\u0434 \u0447\u0435\u0440\u0435\u0437 VK ID.");
    }

    if (error) {
      clearRedirectFragment();
      const messages = {
        access_denied: "Вход через Telegram отменён.",
        identity_conflict: "Не удалось безопасно связать Telegram с существующим аккаунтом. Обратитесь к поддержке.",
        account_unavailable: "Аккаунт Forest Fair недоступен.",
        login_failed: "Не удалось подтвердить вход через Telegram. Попробуйте ещё раз.",
        temporarily_unavailable: "Сервис входа через Telegram временно недоступен."
      };
      throw new Error(messages[error] || "Не удалось выполнить вход через Telegram.");
    }

    // Remove VK's one-time ticket from browser history before the network call.
    if (vkTicket) clearRedirectFragment();
    const data = await request(yandexTicket ? "/api/auth/yandex/exchange" : "/api/auth/telegram/oidc/exchange", {
      method: "POST",
      body: JSON.stringify({ ticket })
    });
    saveSession(data);
    if (!vkTicket && !yandexTicket) clearRedirectFragment();
    return data.user;
  }

  async function loginTelegram() {
    const initData = window.Telegram &&
      window.Telegram.WebApp &&
      window.Telegram.WebApp.initData;

    if (!initData) {
      throw new Error("Для этого способа входа откройте витрину внутри Telegram.");
    }

    const data = await request("/api/auth/telegram", {
      method: "POST",
      body: JSON.stringify({ initData })
    });
    saveSession(data);
    return data.user;
  }

  async function requestEmailCode(email) {
    return request("/api/auth/email/request", {
      method: "POST",
      body: JSON.stringify({ email })
    });
  }

  async function loginEmail(email, code) {
    const data = await request("/api/auth/email/verify", {
      method: "POST",
      body: JSON.stringify({ email, code })
    });
    saveSession(data);
    return data.user;
  }

  async function me() {
    try {
      const data = await request("/api/auth/me", { method: "GET" });
      if (data && data.user) {
        saveSession(data);
        return data.user;
      }
      return null;
    } catch (error) {
      if (error && error.code === "unauthorized") {
        clearSession();
        return null;
      }
      // On network error, retain session state and return cached user if available
      const cached = readSessionMeta();
      if (cached && cached.user) return cached.user;
      throw error;
    }
  }

  async function logout() {
    await request("/api/auth/logout", { method: "POST" });
    window.dispatchEvent(new Event("forestfair:session-ending"));
    clearSession();
    return true;
  }

  window.ForestFairAuth = Object.freeze({
    loginTelegram,
    requestEmailCode,
    loginEmail,
    startTelegramOIDC,
    startVK,
    startYandex,
    yandexLoginAvailable,
    completeTelegramOIDCRedirect,
    me,
    logout,
    request,
    isSignedIn,
    getUser: () => (readSessionMeta() && readSessionMeta().user) || null
  });
})();
