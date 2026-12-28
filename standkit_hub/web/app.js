/*
 * Vanilla JS дашборда standkit — без CDN, без сборки, без фреймворков.
 *
 * Аутентификация: сессионная HttpOnly-cookie ставится сервером при первом
 * переходе по "/?t=<token>" (см. standkit_hub/server.py::_handle_root).
 * Дальше все запросы к /api/* идут через fetch с credentials: "same-origin"
 * (cookie летит автоматически). Мутации (POST/DELETE) ДОПОЛНИТЕЛЬНО несут
 * заголовок X-Standkit-Token — сервер сверяет его с cookie/сессией
 * (double-submit) и с Origin/Referer запроса. Значение токена для заголовка
 * читается из той же cookie на клиенте (она HttpOnly, поэтому JS её прочитать
 * не может напрямую — вместо этого сервер один раз, в момент редиректа с "/?t=",
 * даёт странице возможность запомнить токен через query-параметр текущего
 * перехода; если параметр отсутствует (обычный повторный визит на "/"),
 * запросы на чтение всё равно проходят по cookie, а мутации в этом случае
 * требуют, чтобы пользователь заново открыл дашборд по ссылке с токеном).
 */

(() => {
  "use strict";

  // Токен для заголовка X-Standkit-Token берём из query-параметра "t" ТЕКУЩЕГО
  // запроса (если он есть — значит, страница только что открыта по ссылке
  // из standkit_hub.__main__ и сервер поставил cookie в этом же обмене).
  const urlParams = new URLSearchParams(window.location.search);
  // Токен сервер инжектит в <meta name="standkit-token"> для аутентифицированного
  // запроса (валидный ?t= ИЛИ session-cookie) — работает и после refresh/чистого "/".
  const metaEl = document.querySelector('meta[name="standkit-token"]');
  const metaToken =
    metaEl && metaEl.content && metaEl.content !== "__STANDKIT_TOKEN__" ? metaEl.content : "";
  let sessionToken =
    metaToken || urlParams.get("t") || sessionStorage.getItem("standkit_token") || "";
  if (sessionToken) {
    sessionStorage.setItem("standkit_token", sessionToken);
  }
  if (urlParams.get("t")) {
    // Токен в адресной строке больше не нужен — уберём из URL.
    window.history.replaceState({}, "", window.location.pathname);
  }

  // Версия сборки ЭТОЙ статики — из <meta name="standkit-build">,
  // куда её подставляет сервер, читая файл пакета С ДИСКА (server.py::
  // on_disk_standkit_version). Именно с диска: после `pip install` поверх
  // работающего хаба эта страница уже новая, а код сервера в памяти — ещё
  // старый, и расхождение двух чисел — единственный надёжный признак того,
  // что диспетчер пора перезапустить.
  //
  // Плейсхолдер (файл открыли с диска мимо сервера) или пустая строка —
  // сверка не делается вовсе: показать плашку «версии разошлись» там, где
  // сравнивать не с чем, хуже, чем не показать её никогда.
  const buildMetaEl = document.querySelector('meta[name="standkit-build"]');
  const HUB_BUILD_VERSION_RAW = (buildMetaEl && buildMetaEl.content) || "";
  const HUB_BUILD_VERSION =
    HUB_BUILD_VERSION_RAW && HUB_BUILD_VERSION_RAW.indexOf("__") !== 0
      ? HUB_BUILD_VERSION_RAW
      : "";

  function apiHeaders(mutation) {
    const headers = { "Content-Type": "application/json" };
    if (HUB_BUILD_VERSION) {
      // Сервер использует его, чтобы 404 на неизвестный маршрут отличал
      // «такой функции нет» от «сервер старее страницы» (server.py::
      // _send_unknown_api_route).
      headers["X-Standkit-Build"] = HUB_BUILD_VERSION;
    }
    if (mutation && sessionToken) {
      headers["X-Standkit-Token"] = sessionToken;
    } else if (!mutation && sessionToken) {
      // Не обязателен для чтения (cookie достаточно), но не мешает.
      headers["X-Standkit-Token"] = sessionToken;
    }
    return headers;
  }

  async function apiGet(path) {
    const resp = await fetch(path, { credentials: "same-origin", headers: apiHeaders(false) });
    return handleResponse(resp);
  }

  async function apiSend(method, path, body) {
    const resp = await fetch(path, {
      method,
      credentials: "same-origin",
      headers: apiHeaders(true),
      body: body !== undefined ? JSON.stringify(body) : undefined,
    });
    return handleResponse(resp);
  }

  async function handleResponse(resp) {
    let data = null;
    try {
      data = await resp.json();
    } catch (e) {
      data = null;
    }
    if (!resp.ok) {
      const message = (data && data.error) || `HTTP ${resp.status}`;
      const error = new Error(message);
      // Тело ошибки прокидываем на объекте Error: 409 на Стоп/Рестарт несёт
      // описание найденного процесса (adopt_required/candidate), без которого
      // нельзя показать осмысленное подтверждение усыновления.
      error.status = resp.status;
      error.data = data;
      throw error;
    }
    return data;
  }

  // --- сцены и разделы настроек ---
  //
  // Вкладок больше нет: экранов ровно два — «Стенды» (главный) и «Настройки»
  // (шестерёнка в шапке). Раньше пять равноправных вкладок ставили «Локальный
  // агент», нужный единицам, вровень со списком стендов, ради которого
  // диспетчер и открывают. Разделы настроек — вертикальная рейка внутри
  // второго экрана, а не свёрнутые группы: список разделов виден целиком.

  const SCENES = ["stands", "settings"];

  function currentScene() {
    const el = document.querySelector(".scene.active");
    if (!el) return "stands";
    return el.id === "scene-settings" ? "settings" : "stands";
  }

  function showScene(name) {
    const target = SCENES.indexOf(name) >= 0 ? name : "stands";
    document.querySelectorAll(".scene").forEach((el) => {
      el.classList.toggle("active", el.id === `scene-${target}`);
    });
    const btn = document.getElementById("btn-settings");
    if (btn) btn.classList.toggle("active", target === "settings");
    if (target === "settings") refreshRemoteStatus(); // раздел «MCP-сервер» мог остаться открытым
  }

  function selectSettingsPane(name) {
    document.querySelectorAll("#settings-rail button").forEach((b) => {
      b.classList.toggle("active", b.dataset.pane === name);
    });
    document.querySelectorAll(".settings-pane").forEach((pane) => {
      pane.classList.toggle("active", pane.dataset.pane === name);
    });
    if (name === "mcp") {
      refreshMcpSection(false);
      refreshRemoteStatus();
    }
  }

  function openSettings(pane) {
    showScene("settings");
    if (pane) selectSettingsPane(pane);
  }

  function setupScenes() {
    document.getElementById("settings-rail").addEventListener("click", (evt) => {
      const btn = evt.target.closest("button[data-pane]");
      if (btn) selectSettingsPane(btn.dataset.pane);
    });
    document.getElementById("btn-settings").addEventListener("click", () => {
      showScene(currentScene() === "settings" ? "stands" : "settings");
    });
    document.getElementById("brand-btn").addEventListener("click", () => showScene("stands"));
    // «О программе» больше не модалка: та же информация лежит разделом
    // настроек, рядом с версией MCP и путём к CLI.
    document.getElementById("about-btn").addEventListener("click", () => openSettings("about"));
    // Ссылки «перейти в раздел настроек» (data-open-pane, необязательный data-scroll --
    // id блока внутри раздела): из окна «Обновления», из раздела «Локальный агент».
    document.addEventListener("click", (evt) => {
      const link = evt.target.closest("[data-open-pane]");
      if (!link) return;
      closeUpdatesDialog();
      openSettings(link.dataset.openPane);
      const target = link.dataset.scroll && byId(link.dataset.scroll);
      if (target) target.scrollIntoView({ block: "start", behavior: "smooth" });
    });
    const chip = byId("mcp-chip");
    if (chip) chip.addEventListener("click", () => openSettings("mcp"));
    // Любая кнопка «Открыть лицензию» — из баннера, из модалки, откуда угодно.
    document.querySelectorAll("[data-open-license]").forEach((btn) => {
      btn.addEventListener("click", () => {
        closeUpdatesDialog();
        closeLicenseCritModal();
        openSettings("license");
      });
    });
  }

  // --- тост (обратная связь по действиям окна обновлений и лицензии) ---

  let toastTimer = null;

  function toast(message) {
    const el = document.getElementById("toast");
    if (!el) return;
    el.textContent = message;
    el.classList.add("toast-visible");
    if (toastTimer) clearTimeout(toastTimer);
    // длинное уведомление («скопировано, вставьте туда-то») живёт дольше короткого.
    const ms = Math.max(4000, Math.min(12000, String(message || "").length * 70));
    toastTimer = setTimeout(() => el.classList.remove("toast-visible"), ms);
  }

  // Спиннер прямо на нажатой кнопке: действия канала ходят в сеть и занимают
  // секунды — без видимой занятости кнопку жмут повторно.
  function setButtonBusy(btn, label) {
    if (!btn) return;
    if (btn.dataset.idleLabel === undefined) {
      // `idleLabel` остаётся флагом «кнопка сейчас занята» (на него
      // смотрят render*Row, чтобы не затереть спиннер серединой операции) —
      // но восстановление содержимого идёт по `idleHtml`, иначе кнопка с SVG-
      // иконкой (⟳ «Проверить», ⧉ копировать) теряет иконку навсегда после
      // первого же busy-цикла: textContent её не видит и не возвращает.
      btn.dataset.idleLabel = btn.textContent;
      btn.dataset.idleHtml = btn.innerHTML;
    }
    btn.disabled = true;
    btn.textContent = "";
    const spin = document.createElement("span");
    spin.className = "btn-spinner";
    btn.appendChild(spin);
    btn.appendChild(document.createTextNode(label));
  }

  function clearButtonBusy(btn) {
    if (!btn || btn.dataset.idleLabel === undefined) return;
    if (btn.dataset.idleHtml !== undefined) {
      btn.innerHTML = btn.dataset.idleHtml;
      delete btn.dataset.idleHtml;
    } else {
      btn.textContent = btn.dataset.idleLabel;
    }
    delete btn.dataset.idleLabel;
    btn.disabled = false;
  }

  // --- даты ---
  //
  // Везде, где показывается срок лицензии, формат один: dd.mm.yyyy. Локаль
  // браузера здесь не спрашивается намеренно — дата в баннере, в карточке и в
  // строке состояния обязана выглядеть одинаково, иначе их не сопоставить.

  function formatDate(value) {
    if (!value) return "";
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return String(value);
    const dd = String(parsed.getDate()).padStart(2, "0");
    const mm = String(parsed.getMonth() + 1).padStart(2, "0");
    return `${dd}.${mm}.${parsed.getFullYear()}`;
  }

  /** «1 день / 2 дня / 5 дней» — иначе баннер говорит «через 3 дней». */
  function pluralDays(count) {
    const n = Math.abs(Math.trunc(count));
    const tens = n % 100;
    if (tens >= 11 && tens <= 14) return `${n} дней`;
    const ones = n % 10;
    if (ones === 1) return `${n} день`;
    if (ones >= 2 && ones <= 4) return `${n} дня`;
    return `${n} дней`;
  }

  // --- тема (light/dark/auto) ---
  //
  // ИСТОЧНИК ПРАВДЫ — HubConfig.theme на сервере, а не localStorage браузера.
  // localStorage привязан к origin (включая ПОРТ), и пока хаб стартовал на
  // эфемерном порту, каждый запуск давал новый origin и пустое хранилище —
  // отсюда жалоба «тема не запоминается». Теперь выбор уходит в конфиг через
  // POST /api/settings, а localStorage остался лишь кэшем на случай, если
  // сервер почему-то не подставил атрибут в <html data-theme>.
  //
  // В data-theme лежит РОВНО то, что в конфиге (light|dark|auto). Разрешать
  // "auto" в конкретную тему здесь НЕЛЬЗЯ: это превратило бы выбор «как в
  // системе» в зафиксированный light/dark при первом же сохранении. Разрешение
  // делает CSS через @media (prefers-color-scheme) — см. style.css.

  const THEME_STORAGE_KEY = "standkit_theme";
  // Порядок обхода по клику на переключателе.
  const THEMES = ["auto", "light", "dark"];
  const THEME_LABELS = { auto: "как в системе", light: "светлая", dark: "тёмная" };

  function normalizeTheme(value) {
    return THEMES.indexOf(value) >= 0 ? value : "auto";
  }

  function readCachedTheme() {
    try {
      return localStorage.getItem(THEME_STORAGE_KEY);
    } catch (e) {
      // Приватный режим / отключённое хранилище — не повод ломать дашборд.
      return null;
    }
  }

  function currentTheme() {
    return normalizeTheme(document.documentElement.getAttribute("data-theme"));
  }

  function applyTheme(theme) {
    const normalized = normalizeTheme(theme);
    document.documentElement.setAttribute("data-theme", normalized);
    const btn = document.getElementById("theme-toggle-btn");
    if (btn) {
      btn.title = `Тема: ${THEME_LABELS[normalized]} (клик — следующая)`;
      btn.setAttribute("aria-label", `Тема: ${THEME_LABELS[normalized]}`);
    }
    try {
      localStorage.setItem(THEME_STORAGE_KEY, normalized);
    } catch (e) {
      /* см. readCachedTheme */
    }
    return normalized;
  }

  function setupTheme() {
    // Сервер уже подставил тему в <html data-theme> при отдаче index.html —
    // ничего перерисовывать не нужно, только зафиксировать состояние кнопки.
    // Плейсхолдер остался незаменённым (страница открыта не через хаб) —
    // падаем на кэш, затем на "auto".
    const fromServer = document.documentElement.getAttribute("data-theme");
    const known = THEMES.indexOf(fromServer) >= 0;
    applyTheme(known ? fromServer : readCachedTheme() || "auto");

    document.getElementById("theme-toggle-btn").addEventListener("click", async () => {
      const next = THEMES[(THEMES.indexOf(currentTheme()) + 1) % THEMES.length];
      applyTheme(next);
      try {
        await apiSend("POST", "/api/settings", { theme: next });
      } catch (e) {
        // Тема применена визуально, но не сохранена — честно говорим об этом,
        // иначе после перезагрузки пользователь молча получит прежнюю.
        showActionStatus(`Тема применена, но не сохранена: ${describeApiError(e)}`, true);
      }
    });
  }

  // --- режим отображения: полный дашборд / компактное окно-виджет ---

  const VIEWS = ["full", "compact"];

  function currentView() {
    const value = document.documentElement.getAttribute("data-view");
    return VIEWS.indexOf(value) >= 0 ? value : "full";
  }

  /**
   * Переключает режим перезагрузкой с другим ``?view=``, а не переставляя
   * атрибут на лету.
   *
   * Так режим переживает перезагрузку страницы, попадает в закладку и в
   * ярлык PWA (shortcut «Компактный режим» в manifest.webmanifest), а сервер
   * успевает проставить data-view ДО выполнения JS — компактное окно не
   * мигает полноразмерным дашбордом. Сессионный токен при этом не теряется:
   * он лежит в HttpOnly-cookie, выставленной при первом заходе.
   */
  function setupViewToggle() {
    const btn = document.getElementById("view-toggle-btn");
    if (!btn) return;

    const isCompact = currentView() === "compact";
    // Подпись кнопки — только title/aria-label: сама иконка инлайновый SVG в
    // разметке, и подменять её текстовым глифом («▣»/«▭») значило бы вернуть
    // зависимость от шрифта системы, из-за которой шапка выглядела разной на
    // разных машинах.
    btn.classList.toggle("active", isCompact);
    btn.title = isCompact ? "Обычный режим" : "Компактный режим";
    btn.setAttribute("aria-label", btn.title);

    btn.addEventListener("click", () => {
      const url = new URL(window.location.href);
      if (isCompact) {
        url.searchParams.delete("view");
      } else {
        url.searchParams.set("view", "compact");
      }
      // Токен из адресной строки не тащим: он уже в cookie, а в истории
      // браузера ему делать нечего.
      url.searchParams.delete("t");
      window.location.assign(url.toString());
    });
  }

  // --- раздел «О программе» ---
  //
  // Раньше это была модалка с кнопкой ⓘ. Теперь — раздел настроек: версия
  // диспетчера, версия MCP, адрес и редакция стоят рядом с полем «CLI BPMkit»
  // и карточкой лицензии, то есть ровно там, где их и ищут, когда что-то не
  // сходится. Значения проставляются textContent (см. шапку index.html).

  let hubVersion = "";
  // Пространство имён ссылок на секреты стендов: с BPMkit -- его, без него -- своё.
  let secretRefPrefix = "standkit:";

  async function loadVersionInfo() {
    const el = document.getElementById("about-version");
    const originEl = document.getElementById("about-origin");
    if (originEl) originEl.textContent = window.location.origin;
    try {
      const data = await apiGet("/api/version");
      hubVersion = data.version || "";
      secretRefPrefix = data.secret_ref_prefix || secretRefPrefix;
      document.querySelectorAll("[data-stand-ref]").forEach((input) => {
        input.placeholder = `${secretRefPrefix}имя:${input.dataset.standRef}`;
      });
      el.textContent = hubVersion ? `BPMkitStand ${hubVersion}` : "н/д";
      //: «Редакция: с каналом обновлений» — перевод внутреннего
      // edition=companion. Пользователь спрашивает не про редакцию, а про то,
      // будут ли приходить обновления и что делать, если нет; ссылка ведёт
      // ровно туда, где это чинится. Настоящий статус канала (лицензия
      // истекла/отозвана) приходит отдельным снимком — см. renderAboutUpdates.
      renderAboutUpdates(data.edition);
      checkVersionSkew(hubVersion);
      reportInstallOutcome();
      reportHubUpdateOutcome();
    } catch (e) {
      el.textContent = `ошибка: ${describeApiError(e)}`;
    }
  }

  // --- рассинхрон версий страницы и сервера ---
  //
  // Статика читается с диска на каждый запрос, код сервера — из памяти
  // процесса. `pip install` поверх работающего хаба даёт новую страницу на
  // старом сервере: «О программе» показывает версию из ПАМЯТИ (то есть врёт
  // относительно того, что лежит на диске), а новые разделы зовут маршруты,
  // которых у старого сервера нет. Плашка ставит перед пользователем ровно
  // тот вопрос, который он может решить — перезапустить диспетчер.

  function showVersionSkewBanner(pageVersion, serverVersion) {
    const banner = document.getElementById("version-skew-banner");
    const text = document.getElementById("version-skew-text");
    if (!banner || !text) return;
    text.textContent =
      `Диспетчер обновлён до ${pageVersion}, а сервер работает на ${serverVersion}. ` +
      "Перезапустите диспетчер, чтобы страница и сервер снова совпали.";
    banner.hidden = false;
  }

  function checkVersionSkew(serverVersion) {
    // Плейсхолдер (запуск из исходников) — сверять нечего, см.
    // HUB_BUILD_VERSION. Пустая версия сервера — тоже: это ошибка чтения
    // /api/version, о ней уже сказано в «О программе».
    if (!HUB_BUILD_VERSION || !serverVersion) return;
    if (HUB_BUILD_VERSION === serverVersion) return;
    showVersionSkewBanner(HUB_BUILD_VERSION, serverVersion);
  }

  // --- модалка "Зарегистрировать стенд" ---
  //
  // Регистрирует УЖЕ существующий стенд в общем реестре (POST
  // /api/stand/register, см. standkit_hub/server.py::_api_stand_register) —
  // НЕ провижининг. Та же разметка/классы, что у модалки "О программе" (см.
  // style.css .modal-overlay/.modal-box), плюс собственные условные блоки
  // полей (agent_*/iis_*/docker_*/k8s_*), которые показываются по значению
  // select'ов transport/host_kind без сторонних либ.

  /** адрес удалённого стенда одной строкой → схема/хост/порт.
   * Адрес вставляют из браузера как есть; без схемы считаем https. Порт без явного
   * указания — 0 («по схеме»: 443/80), а не дефолт локального стенда 5000.
   * Префикс пути (стенд за прокси на подпути) сохраняется, хвостовой «/» снимается. */
  function parseStandUrl(raw) {
    let text = String(raw || "").trim();
    if (!text) return { ok: false, error: "Укажите адрес стенда, например https://crm.example.ru" };
    if (!/^[a-z][a-z0-9+.-]*:\/\//i.test(text)) text = `https://${text}`;
    let u;
    try {
      u = new URL(text);
    } catch (e) {
      return { ok: false, error: `Адрес стенда не разобран: ${String(raw).trim()}` };
    }
    const scheme = u.protocol.replace(/:$/, "").toLowerCase();
    if (scheme !== "http" && scheme !== "https") {
      return { ok: false, error: "Адрес стенда: допустимы только http:// и https://" };
    }
    if (!u.hostname) return { ok: false, error: "Адрес стенда: не указан хост" };
    const port = u.port ? Number(u.port) : 0;
    const path = (u.pathname || "").replace(/\/+$/, "");
    const hostPart = u.host; // с портом, если он указан явно
    return {
      ok: true,
      scheme,
      host: u.hostname,
      port,
      effectivePort: port || (scheme === "https" ? 443 : 80),
      url: `${scheme}://${hostPart}${path}`,
    };
  }

  /** Поле внутри СКРЫТОГО условного блока (на любом уровне вложенности) на сервер не
   * уходит: так скрытые для удалённого стенда локальные поля не попадают в реестр. */
  function inHiddenRegisterBlock(input) {
    let el = input ? input.parentElement : null;
    while (el) {
      if (el.hidden && el.classList &&
          (el.classList.contains("register-conditional") || el.classList.contains("register-local"))) {
        return true;
      }
      el = el.parentElement;
    }
    return false;
  }

  // подсказка о последствии пустого публичного адреса маршрута этажа пользователя
  function updatePublicUrlHint() {
    const form = document.getElementById("register-form");
    const input = form && form.elements.namedItem("public_url");
    const hint = document.getElementById("register-public-url-empty-hint");
    if (!input || !hint) return;
    hint.hidden = !!input.value.trim();
  }

  function updateRegisterConditionalFields() {
    updatePublicUrlHint();
    const form = document.getElementById("register-form");
    const transport = form.elements.namedItem("transport").value;
    const hostKind = form.elements.namedItem("host_kind").value;
    const isHttp = transport === "http";
    // У удалённого стенда схема берётся из адреса (stand_url), а не из select'а
    // локальной схемы, который для него скрыт.
    let scheme = form.elements.namedItem("stand_scheme").value;
    if (isHttp) {
      const parsed = parseStandUrl(form.elements.namedItem("stand_url").value);
      scheme = parsed.ok ? parsed.scheme : "";
    }
    form.querySelectorAll(".register-conditional[data-when-transport]").forEach((el) => {
      el.hidden = el.dataset.whenTransport !== transport;
    });
    // локальные поля (хостинг, каталоги, схема/хост/порт, Redis, движок)
    // для transport=http скрыты; БД — только при «Есть доступ к БД».
    form.querySelectorAll("[data-hide-when-transport]").forEach((el) => {
      el.hidden = el.dataset.hideWhenTransport.split(" ").includes(transport);
    });
    form.querySelectorAll("[data-db-block]").forEach((el) => {
      // у стенда BPMkit Server локальной БД нет вовсе
      el.hidden = transport === "server" || (isHttp && !form.elements.namedItem("has_db").checked);
    });
    form.querySelectorAll(".register-conditional[data-when-host-kind]").forEach((el) => {
      el.hidden = isHttp || transport === "server" || el.dataset.whenHostKind !== hostKind;
    });
    // verify_tls показываем только при stand_scheme=https: на http флаг ничего
    // не меняет и лишь путает. Механика — та же самая, третий
    // атрибут data-when-*, а не отдельная ветка «на новый лад».
    form.querySelectorAll(".register-conditional[data-when-scheme]").forEach((el) => {
      el.hidden = transport === "server" || el.dataset.whenScheme !== scheme;
    });
  }

  function showRegisterFormError(message) {
    const el = document.getElementById("register-form-error");
    el.textContent = message;
    el.classList.toggle("visible", !!message);
  }

  // Режим модалки: "create" — «Зарегистрировать стенд», "edit" — «Изменить»
  // существующего (та же форма, POST /api/stand/update, имя не меняется).
  // session растёт при открытии и закрытии формы: запоздавший ответ прежней не применяется.
  // dbPwTouched -- человек сам щёлкнул флажок пароля БД, его выбор не меняем.
  const registerState = { mode: "create", name: null, hasDbSecret: false, dbPwTouched: false, session: 0 };

  // Перечитывание состояния секрета, пока оно «проверяется»: пауза и предел попыток
  // (с запасом больше таймаута CLI на сервере).
  const DB_SECRET_RECHECK_MS = 2000;
  const DB_SECRET_RECHECK_LIMIT = 90;

  const DEFAULT_DB_PORTS = { postgres: "5432", mssql: "" };

  function setRegisterMode(mode, name) {
    registerState.mode = mode;
    registerState.name = name || null;
    registerState.session += 1;
    const edit = mode === "edit";
    document.getElementById("register-modal-title").textContent = edit
      ? `Изменить стенд ${name}`
      : "Зарегистрировать стенд";
    document.getElementById("register-modal-submit-btn").textContent = edit ? "Сохранить" : "Зарегистрировать";
    document.getElementById("register-edit-note").hidden = !edit;
    document.getElementById("register-intro").hidden = edit;
    const nameInput = document.getElementById("register-form").elements.namedItem("name");
    nameInput.readOnly = edit;
  }

  function resetRegisterAuxUi() {
    document.getElementById("register-probe-status").textContent = "";
    document.getElementById("register-pw-row").hidden = true;
    registerState.dbPwTouched = false;
    setEngineField(null);
    const result = document.getElementById("register-test-result");
    result.hidden = true;
    result.textContent = "";
    document.getElementById("register-legacy-secrets").hidden = true;
    document.querySelectorAll("[data-stand-secret-status]").forEach((el) => {
      el.textContent = "";
    });
  }

  function openRegisterModal() {
    const overlay = document.getElementById("register-modal-overlay");
    const form = document.getElementById("register-form");
    // reset() возвращает КАЖДОЕ поле к его разметочному дефолту — в том числе
    // select схемы (http) и чекбокс verify_tls (checked). Пересчёт условных
    // блоков строго ПОСЛЕ reset: иначе видимость осталась бы от прошлого
    // открытия и не совпала бы со значениями в полях.
    form.reset();
    setRegisterMode("create");
    registerState.hasDbSecret = false;
    showRegisterFormError("");
    document.getElementById("iis-detect-status").textContent = "";
    resetRegisterAuxUi();
    updateRegisterConditionalFields();
    overlay.hidden = false;
    form.elements.namedItem("name").focus();
  }

  // --- форма «Изменить» существующего стенда ---

  function setFormValue(form, name, value) {
    const input = form.elements.namedItem(name);
    if (!input || value === null || value === undefined) return;
    if (input.type === "checkbox") {
      input.checked = !!value;
    } else if ((name === "db_port" || name === "redis_port" || name === "stand_port") && Number(value) === 0) {
      input.value = "";
    } else {
      input.value = String(value);
    }
  }

  async function openEditModal(name) {
    let data;
    try {
      data = await apiGet(`/api/stand/${encodeURIComponent(name)}/config`);
    } catch (e) {
      showActionStatus(`Не удалось прочитать запись стенда ${name}: ${describeApiError(e)}`, true);
      return;
    }
    const overlay = document.getElementById("register-modal-overlay");
    const form = document.getElementById("register-form");
    form.reset();
    setRegisterMode("edit", name);
    showRegisterFormError("");
    document.getElementById("iis-detect-status").textContent = "";
    resetRegisterAuxUi();
    setFormValue(form, "name", name);
    const cfg = (data && data.config) || {};
    Object.keys(cfg).forEach((key) => {
      if (key === "engine") return;
      setFormValue(form, key, cfg[key]);
    });
    setEngineField(cfg.engine && cfg.engine.type ? cfg.engine : null);
    if (cfg.transport === "http") {
      // запись без stand_url (заведена до поля адреса) — адрес собирается
      // из схемы/хоста/порта; БД-блок открыт, если у записи есть адрес БД.
      if (!cfg.stand_url && cfg.stand_host) {
        const scheme = String(cfg.stand_scheme || "http").toLowerCase();
        const port = Number(cfg.stand_port) || 0;
        const defaultPort = scheme === "https" ? 443 : 80;
        setFormValue(form, "stand_url",
          `${scheme}://${cfg.stand_host}${port && port !== defaultPort ? `:${port}` : ""}`);
      }
      form.elements.namedItem("has_db").checked = !!cfg.db_host;
    }
    updateRegisterConditionalFields();
    // «проверяется» и «узнать не удалось» -- не «секрета нет»: молча его не перезаписываем.
    const dbState = dbSecretState(data);
    registerState.hasDbSecret = dbState !== "absent";
    document.getElementById("register-legacy-secrets").hidden = !(data && data.legacy_secrets);
    if (data && data.has_db_secret) {
      document.getElementById("register-probe-status").textContent = "Секрет пароля БД в хранилище задан.";
    }
    overlay.hidden = false;
    if (dbState === "checking") recheckDbSecret(name);
  }

  function dbSecretState(data) {
    return (data && data.db_secret_state) || (data && data.has_db_secret ? "present" : "absent");
  }

  /** Состояние секрета выяснилось после открытия формы: флажок -- по правилу регистрации. */
  function applyDbSecretState(state) {
    registerState.hasDbSecret = state !== "absent";
    const pwBox = document.getElementById("register-form").elements.namedItem("db_password_from_config");
    if (!document.getElementById("register-pw-row").hidden && !registerState.dbPwTouched) {
      pwBox.checked = !registerState.hasDbSecret;
    }
    const statusEl = document.getElementById("register-probe-status");
    if (state === "present" && !statusEl.textContent) {
      statusEl.textContent = "Секрет пароля БД в хранилище задан.";
    }
  }

  async function recheckDbSecret(name) {
    const session = registerState.session;
    for (let attempt = 0; attempt < DB_SECRET_RECHECK_LIMIT; attempt += 1) {
      await new Promise((resolve) => setTimeout(resolve, DB_SECRET_RECHECK_MS));
      if (registerState.session !== session) return;
      let data;
      try {
        data = await apiGet(`/api/stand/${encodeURIComponent(name)}/config`);
      } catch (e) {
        continue;
      }
      if (registerState.session !== session) return;
      const state = dbSecretState(data);
      if (state === "checking") continue;
      applyDbSecretState(state);
      return;
    }
  }

  // --- секреты стенда в форме: «Задать…» и перенос из старого хранилища ---

  /** Пароль уходит сразу в хранилище секретов; в форме и в реестре остаётся только ссылка. */
  async function setStandSecret(form, btn) {
    const kind = btn.dataset.standSecret;
    const input = form.elements.namedItem(`secret_ref_${kind}`);
    const statusEl = form.querySelector(`[data-stand-secret-status="${kind}"]`);
    const name = form.elements.namedItem("name").value.trim();
    const ref = input.value.trim() || (name ? `${secretRefPrefix}${name}:${kind}` : "");
    if (!ref) {
      showRegisterFormError("Сначала укажите имя стенда.");
      return;
    }
    const value = window.prompt(`Значение секрета для '${ref}' (не будет отображено повторно):`);
    if (value === null || value === "") return;
    showRegisterFormError("");
    btn.disabled = true;
    paintSecretStatus(statusEl, "checking");
    statusEl.textContent = "сохраняем…";
    try {
      await apiSend("POST", `/api/secret/${encodeURIComponent(ref)}`, { value });
      input.value = ref;
      if (kind === "db") {
        // секрет только что задан руками: прежняя проверка неактуальна, конфигом не перетираем
        registerState.session += 1;
        applyDbSecretState("present");
      }
      paintSecretStatus(statusEl, "present");
    } catch (e) {
      statusEl.textContent = "";
      showRegisterFormError(describeApiError(e));
    } finally {
      btn.disabled = false;
    }
  }

  async function migrateStandSecrets(form) {
    const btn = document.getElementById("register-migrate-btn");
    const name = registerState.name;
    if (!name) return;
    btn.disabled = true;
    showRegisterFormError("");
    try {
      const data = await apiSend("POST", `/api/stand/${encodeURIComponent(name)}/migrate-secrets`);
      Object.keys(data.refs || {}).forEach((field) => setFormValue(form, field, data.refs[field]));
      document.getElementById("register-legacy-secrets").hidden = true;
      const kept = data.already_set || [];
      toast(kept.length
        ? `В BPMkit уже был секрет ${kept.join(", ")} — используется он`
        : "Секреты перенесены в BPMkit");
    } catch (e) {
      showRegisterFormError(describeApiError(e));
    } finally {
      btn.disabled = false;
    }
  }

  // --- движок исполнения (скрытое поле engine + строка-подсказка) ---

  function setEngineField(engine) {
    const form = document.getElementById("register-form");
    const input = form.elements.namedItem("engine");
    const row = document.getElementById("register-engine-row");
    if (engine && engine.type) {
      input.value = JSON.stringify(engine);
      document.getElementById("register-engine-text").textContent =
        engine.wsc_dll ? `${engine.type} (${engine.wsc_dll})` : String(engine.type);
      row.hidden = false;
    } else {
      input.value = "";
      row.hidden = true;
    }
  }

  function closeRegisterModal() {
    registerState.session += 1;
    document.getElementById("register-modal-overlay").hidden = true;
  }

  // Поля формы, которые вообще уходят в JSON-тело запроса. Текстовые — только
  // НЕПУСТЫЕ (сервер и так игнорирует пустые строки, но так тело запроса
  // компактнее и понятнее в логах/отладке); чекбоксы — всегда, настоящим
  // boolean (см. collectRegisterPayload). Список обязан быть подмножеством
  // server.py::_REGISTER_ALLOWED_FIELDS плюс "name" (его сервер обрабатывает
  // отдельно, как ключ записи реестра) — согласованность держит тест
  // tests/test_hub_register.py. Пароли в форме сознательно отсутствуют —
  // только secret_ref_* (agent_secret_ref).
  const _REGISTER_FIELD_NAMES = [
    "name",
    "transport",
    "host_kind",
    "stand_dir",
    "logs_dir",
    "stand_scheme",
    "verify_tls",
    "stand_host",
    "stand_port",
    "db_type",
    "db_host",
    "db_port",
    "db_name",
    // Пользователь БД и ссылка на секрет с её паролем (сам пароль в форме
    // отсутствует), движок исполнения (JSON из скрытого поля, заполняется по
    // найденному в папке стенда WorkspaceConsole).
    "db_user",
    "secret_ref_db",
    "engine",
    "redis_host",
    "redis_port",
    "agent_url",
    "agent_secret_ref",
    // стенд BPMkit Server (значение токена сюда не входит -- см. saveServerToken)
    "server_url",
    "server_stand",
    "server_secret_ref",
    // удалённый стенд — адрес одной строкой и учётка администратора
    // (сам пароль — только в хранилище секретов, в форме лишь ссылка на него).
    "stand_url",
    "admin_user",
    "secret_ref_admin",
    // публичный адрес маршрута этажа пользователя BPMkit Server (ссылки на файлы чата)
    "public_url",
    // Доверие к сертификату АГЕНТА. Живут в условном блоке
    // транспорта agent (data-when-transport), поэтому при transport=local не
    // уезжают на сервер вовсе — включая чекбокс (см. ветку block.hidden ниже).
    "agent_ca",
    "agent_verify_tls",
    "iis_site",
    "iis_app_pool",
    "docker_container",
    "docker_compose_file",
    "docker_compose_service",
    "k8s_namespace",
    "k8s_deployment",
  ];

  function collectRegisterPayload(form) {
    const payload = {};
    _REGISTER_FIELD_NAMES.forEach((field) => {
      const input = form.elements.namedItem(field);
      if (!input) return;

      // Поле из СКРЫТОГО условного блока не отправляем вовсе. Для текстовых
      // полей (agent_*/iis_*/docker_*/k8s_*) это выходило само собой: скрытый
      // блок обычно пуст, а пустая строка отсекается ниже. Для чекбокса так не
      // выйдет — значение у него есть всегда, и при stand_scheme=http в реестр
      // уезжал бы бессмысленный verify_tls. Одно правило закрывает оба случая
      // и заодно чинит старую мелочь: заполнил IIS-поля, передумал и выбрал
      // docker — их значения больше не едут на сервер.
      if (inHiddenRegisterBlock(input)) return;

      if (input.type === "checkbox") {
        // ГРАБЛЯ: у чекбокса input.value — это "on" независимо
        // от того, снят флажок или нет. Если собирать его как строку, ветка
        // "пустое не отправляем" ниже никогда не сработает, а СНЯТЫЙ флажок
        // приедет как "on" — то есть «выключено» превратится во «включено».
        // Убрать же чекбокс из тела при снятом флажке тоже нельзя: сервер
        // применит дефолт модели (verify_tls=true) и молча вернёт проверку
        // сертификата. Единственный правильный вариант — настоящий boolean из
        // .checked, и БЕЗ проверки на пустоту (false — валидное значение).
        payload[field] = input.checked;
        return;
      }

      if (field === "engine") {
        // Скрытое поле хранит JSON объекта движка; пустое в «Изменить» снимает движок.
        const rawEngine = input.value.trim();
        if (!rawEngine) {
          if (registerState.mode === "edit") payload.engine = null;
          return;
        }
        try {
          payload.engine = JSON.parse(rawEngine);
        } catch (e) {
          /* битый JSON в скрытом поле не отправляем */
        }
        return;
      }

      const value = input.value.trim();
      if (!value) {
        // «Изменить»: пустое поле — осознанная очистка значения в реестре.
        if (registerState.mode === "edit" && field !== "name") payload[field] = "";
        return;
      }
      payload[field] = value;
    });
    // Порт Redis предзаполнен 6379, но без адреса пара невалидна: порт без host не шлём.
    if (!payload.redis_host) {
      if (registerState.mode === "edit") payload.redis_port = "";
      else delete payload.redis_port;
    }
    if (payload.transport === "http") {
      // адрес — единственный источник схемы/хоста/порта удалённого стенда;
      // порт без явного указания — 0 («по схеме»), дефолт 5000 сюда не утекает.
      // Redis удалённому стенду не нужен — пустая пара не шлётся вовсе.
      delete payload.redis_port;
      const parsed = parseStandUrl(payload.stand_url);
      if (parsed.ok) {
        payload.stand_url = parsed.url;
        payload.stand_scheme = parsed.scheme;
        payload.stand_host = parsed.host;
        payload.stand_port = parsed.port;
      }
      // Сервер очищает поля БД, если доступа к ней нет (переключатель снят).
      payload.db_access = !!form.elements.namedItem("has_db").checked;
    }
    // Пароль БД из конфига стенда в хранилище секретов (значение страница не видит).
    const pwBox = form.elements.namedItem("db_password_from_config");
    if (pwBox && pwBox.checked && !inHiddenRegisterBlock(pwBox)) payload.db_password_from_config = true;
    return payload;
  }

  /** Токен стенда BPMkit Server: из защищённого поля прямо в хранилище секретов BPMkit
   * (ref -- из записи). В тело регистрации и в реестр значение не попадает. */
  async function saveServerToken(form, saved) {
    const input = form.elements.namedItem("server_token");
    const value = input ? input.value.trim() : "";
    if (input) input.value = "";
    if (!value || !saved.server_secret_ref) return;
    const ref = saved.server_secret_ref;
    await apiSend("POST", `/api/secret/${encodeURIComponent(ref)}`, { value });
  }

  /** что не так с формой удалённого стенда до отправки (или ""). */
  function registerHttpFormError(form) {
    if (form.elements.namedItem("transport").value !== "http") return "";
    const parsed = parseStandUrl(form.elements.namedItem("stand_url").value);
    if (!parsed.ok) return parsed.error;
    if (!form.elements.namedItem("admin_user").value.trim()) {
      return "Укажите логин администратора стенда (admin_user) — молча Supervisor не подставляется";
    }
    return "";
  }

  // Закрытие модалки кликом по подложке — но ТОЛЬКО если нажатие (mousedown)
  // началось на самой подложке. Иначе выделение текста мышью внутри окна,
  // отпущенное за его пределами (на подложке/за окном), ложно закрывает
  // модалку: браузер шлёт click на общего предка mousedown/mouseup — подложку.
  function bindOverlayDismiss(overlay, onClose) {
    let pressStartedOnOverlay = false;
    overlay.addEventListener("mousedown", (evt) => {
      pressStartedOnOverlay = evt.target === overlay;
    });
    overlay.addEventListener("click", (evt) => {
      if (evt.target === overlay && pressStartedOnOverlay) onClose();
      pressStartedOnOverlay = false;
    });
  }

  // Кнопка «Определить автоматически» для host_kind=iis: спрашивает сервер,
  // какой IIS-сайт соответствует введённым каталогу/порту (POST /api/iis/detect),
  // и заполняет iis_site/iis_app_pool. Пользователь всегда может исправить
  // подставленные значения — это подсказка, а не автоматика вместо него.
  async function detectIisSite(form) {
    const statusEl = document.getElementById("iis-detect-status");
    const btn = document.getElementById("iis-detect-btn");
    const standDir = form.elements.namedItem("stand_dir").value.trim();
    const standPort = form.elements.namedItem("stand_port").value.trim();
    if (!standDir) {
      statusEl.textContent = "Сначала укажите каталог стенда (stand_dir).";
      return;
    }
    btn.disabled = true;
    statusEl.textContent = "Ищем сайт в IIS…";
    try {
      const data = await apiSend("POST", "/api/iis/detect", {
        stand_dir: standDir,
        stand_port: standPort ? Number(standPort) : 0,
      });
      const match = (data && data.match) || {};
      if (match.site) form.elements.namedItem("iis_site").value = match.site;
      if (match.app_pool) form.elements.namedItem("iis_app_pool").value = match.app_pool;
      const how = match.matched_by === "binding" ? "по биндингу порта" : "по каталогу сайта";
      statusEl.textContent = `Найден сайт «${match.site || "?"}» (${how}).`;
    } catch (e) {
      statusEl.textContent = describeApiError(e);
    } finally {
      btn.disabled = false;
    }
  }

  // --- «Заполнить из конфигов» (POST /api/stands/probe-folder) ---
  //
  // По папке инстанса сервер читает ConnectionStrings.config, appsettings.json и ищет
  // WorkspaceConsole. Пароли в ответе нет — только отметка password_in_config. Форма
  // заполняется найденным, пользователь правит; пустого найденное не затирает.

  function describeProbe(data) {
    const lines = [];
    const db = data.db;
    if (db) {
      const hostPort = `${db.db_host || "?"}${db.db_port ? ":" + db.db_port : ""}`;
      const pw = db.windows_auth ? "встроенная аутентификация Windows" : `пароль в конфиге: ${db.password_in_config ? "да" : "нет"}`;
      lines.push(`БД ${db.db_type || "?"} ${hostPort}${db.db_name ? " / " + db.db_name : ""}${db.db_user ? ", пользователь " + db.db_user : ""} (${pw})`);
    }
    const redis = data.redis;
    if (redis) {
      lines.push(`Redis ${redis.host}:${redis.port}${redis.db !== null && redis.db !== undefined ? " db " + redis.db : ""} (пароль в конфиге: ${redis.password_in_config ? "да" : "нет"})`);
    }
    if (data.site) lines.push(`сайт ${data.site.scheme}://…:${data.site.port}`);
    if (data.engine) lines.push(`движок ${data.engine.type}`);
    const found = lines.length ? "Найдено: " + lines.join("; ") + "." : "В конфигах ничего не найдено.";
    const notes = (data.notes || []).map((n) => "• " + n);
    return [found].concat(notes).join("\n");
  }

  function applyProbeToForm(form, data) {
    const db = data.db;
    if (db) {
      if (db.db_type) form.elements.namedItem("db_type").value = db.db_type;
      if (db.db_host) setFormValue(form, "db_host", db.db_host);
      if (db.db_port) setFormValue(form, "db_port", db.db_port);
      else syncDbPortDefault(form);
      if (db.db_name) setFormValue(form, "db_name", db.db_name);
      if (db.db_user) setFormValue(form, "db_user", db.db_user);
    }
    const redis = data.redis;
    if (redis) {
      setFormValue(form, "redis_host", redis.host);
      setFormValue(form, "redis_port", redis.port);
    }
    const site = data.site;
    if (site) {
      setFormValue(form, "stand_port", site.port);
      if (site.scheme) form.elements.namedItem("stand_scheme").value = site.scheme;
      if (site.host) setFormValue(form, "stand_host", site.host);
    }
    if (data.engine) setEngineField(data.engine);
    const pwRow = document.getElementById("register-pw-row");
    const pwBox = form.elements.namedItem("db_password_from_config");
    const pwWasHidden = pwRow.hidden;
    pwRow.hidden = !(db && db.password_in_config);
    // одно правило для «Зарегистрировать» и «Изменить». Пароль найден в конфиге
    // -- флажок включён по умолчанию (один раз, при появлении строки; выбор человека при
    // повторной пробе не сбрасывается), КРОМЕ случая, когда секрет пароля БД уже лежит в
    // хранилище: перезаписывать его молча нельзя, там флажок включается руками.
    if (pwRow.hidden) pwBox.checked = registerState.dbPwTouched = false;
    else if (pwWasHidden) pwBox.checked = !registerState.hasDbSecret;
    updateRegisterConditionalFields();
  }

  async function probeInstanceFolder(form) {
    const statusEl = document.getElementById("register-probe-status");
    const btn = document.getElementById("register-probe-btn");
    const dir = form.elements.namedItem("stand_dir").value.trim();
    if (!dir) {
      statusEl.textContent = "Сначала укажите каталог стенда (папку инстанса).";
      return;
    }
    btn.disabled = true;
    statusEl.textContent = "Читаем конфиги…";
    try {
      const data = await apiSend("POST", "/api/stands/probe-folder", { path: dir });
      applyProbeToForm(form, data);
      statusEl.textContent = describeProbe(data);
    } catch (e) {
      statusEl.textContent = describeApiError(e);
    } finally {
      btn.disabled = false;
    }
  }

  // Порт БД по умолчанию: PostgreSQL 5432 предзаполнен, у MSSQL порта «по умолчанию»
  // в форме нет (экземпляры слушают разные порты). Меняем только значение, которое
  // само было дефолтом другого движка или пустое, — введённое руками не трогаем.
  function syncDbPortDefault(form) {
    const type = form.elements.namedItem("db_type").value;
    const port = form.elements.namedItem("db_port");
    const cur = port.value.trim();
    if (cur === "" || cur === DEFAULT_DB_PORTS.postgres || cur === DEFAULT_DB_PORTS.mssql) {
      port.value = DEFAULT_DB_PORTS[type] !== undefined ? DEFAULT_DB_PORTS[type] : "";
    }
    port.placeholder = type === "mssql" ? "1433 или порт экземпляра" : "";
  }

  // --- кнопка «Тест» (POST /api/stands/test-connection) ---

  const TEST_MARKS = { ok: "✓", warn: "!", fail: "✕", skip: "–" };

  function renderRegisterTest(data) {
    const list = document.getElementById("register-test-result");
    list.textContent = "";
    const checks = (data && data.checks) || [];
    const fails = checks.filter((c) => c.status === "fail").length;
    const warns = checks.filter((c) => c.status === "warn").length;
    const summary = document.createElement("li");
    summary.className = "rt-summary " + (fails ? "rt-fail" : "rt-ok");
    summary.textContent = fails
      ? `Есть ошибки: ${fails}`
      : warns
      ? "Ошибок нет, есть замечания"
      : checks.some((c) => c.status === "skip" && c.id.startsWith("server."))
      ? "Ошибок нет, но проверено не всё"
      : "Все проверки пройдены";
    list.appendChild(summary);
    checks.forEach((c) => {
      const li = document.createElement("li");
      li.className = "rt-row rt-" + c.status;
      const mark = document.createElement("span");
      mark.className = "rt-mark";
      mark.textContent = TEST_MARKS[c.status] || "?";
      const label = document.createElement("b");
      label.textContent = c.label;
      li.appendChild(mark);
      li.appendChild(label);
      li.appendChild(document.createTextNode(" — " + c.message));
      list.appendChild(li);
    });
    list.hidden = false;
  }

  async function runRegisterTest(form) {
    const btn = document.getElementById("register-test-btn");
    const list = document.getElementById("register-test-result");
    const payload = collectRegisterPayload(form);
    // Пароль БД для проверки входа: секрет по secret_ref_db, а если его нет — пароль из
    // конфига стенда (читает сервер, наружу он не выводится).
    const pwRow = document.getElementById("register-pw-row");
    payload.use_config_password = !pwRow.hidden && !inHiddenRegisterBlock(pwRow);
    if (payload.transport === "http") {
      // Проба сайта: у адреса без порта — порт по схеме (443/80), а не «порт не задан».
      const parsed = parseStandUrl(payload.stand_url);
      if (parsed.ok) payload.stand_port = parsed.effectivePort;
    }
    if (payload.transport === "server") {
      // Ещё не сохранённый токен проверяется из поля формы; пустое поле -- из хранилища.
      const token = form.elements.namedItem("server_token");
      if (token && token.value.trim()) payload.server_token = token.value.trim();
    }
    btn.disabled = true;
    list.hidden = false;
    list.textContent = "";
    const wait = document.createElement("li");
    wait.className = "rt-row rt-skip";
    wait.textContent = payload.transport === "server"
      ? "Проверяем… первый запуск BPMkit может занять до минуты" : "Проверяем…";
    list.appendChild(wait);
    try {
      const data = await apiSend("POST", "/api/stands/test-connection", payload);
      renderRegisterTest(data);
    } catch (e) {
      list.textContent = "";
      const li = document.createElement("li");
      li.className = "rt-row rt-fail";
      li.textContent = describeApiError(e);
      list.appendChild(li);
    } finally {
      btn.disabled = false;
    }
  }

  // --- выбор папки: нативный диалог ОС, а если его нет — встроенный обзор ---
  //
  // POST /api/pick поднимает диалог ОС и отдаёт путь. Нет диалога (error) — открываем
  // встроенный обзор подкаталогов (POST /api/fs/browse). Отмена диалога — просто выход.

  const fsState = { resolve: null, current: "", parent: null, roots: true };

  function fsError(message) {
    const el = document.getElementById("fs-browser-error");
    el.textContent = message || "";
    el.classList.toggle("visible", !!message);
  }

  async function fsLoad(path) {
    fsError("");
    let data;
    try {
      data = await apiSend("POST", "/api/fs/browse", { path });
    } catch (e) {
      fsError(describeApiError(e));
      return;
    }
    fsState.current = data.path || "";
    fsState.parent = data.parent;
    fsState.roots = !!data.roots;
    document.getElementById("fs-browser-path").value = fsState.current;
    document.getElementById("fs-browser-up-btn").disabled = fsState.roots;
    document.getElementById("fs-browser-select-btn").disabled = fsState.roots;
    const list = document.getElementById("fs-browser-list");
    list.textContent = "";
    (data.dirs || []).forEach((d) => {
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.type = "button";
      b.className = "fs-item";
      b.textContent = d.name;
      b.title = d.path;
      b.addEventListener("click", () => fsLoad(d.path));
      li.appendChild(b);
      list.appendChild(li);
    });
    if (!(data.dirs || []).length) {
      const li = document.createElement("li");
      li.className = "fs-empty";
      li.textContent = fsState.roots ? "Дисков не найдено" : "Подкаталогов нет";
      list.appendChild(li);
    }
    const hint = [];
    if (data.is_instance) hint.push("Здесь найден ConnectionStrings.config — это папка инстанса.");
    if (data.truncated) hint.push("Показаны не все подкаталоги — введите путь вручную.");
    document.getElementById("fs-browser-hint").textContent = hint.join(" ");
  }

  function closeFsBrowser(result) {
    document.getElementById("fs-browser-overlay").hidden = true;
    const resolve = fsState.resolve;
    fsState.resolve = null;
    if (resolve) resolve(result || null);
  }

  function openFsBrowser(initial) {
    return new Promise((resolve) => {
      if (fsState.resolve) fsState.resolve(null);
      fsState.resolve = resolve;
      document.getElementById("fs-browser-overlay").hidden = false;
      fsLoad(initial || "").then(() => {
        // Стартовый путь мог не существовать — тогда показываем диски.
        if (initial && !fsState.current) fsLoad("");
      });
    });
  }

  async function pickFolder(initial) {
    try {
      const data = await apiSend("POST", "/api/pick", {
        kind: "dir",
        title: "Выберите папку",
        initial: initial || "",
      });
      if (data && data.path) return data.path;
      // самодельный обзор -- только когда нативного окна на машине нет вовсе
      // (no_dialog). Любой другой отказ -- честное сообщение, а не «странное» окно вместо
      // обычного окна выбора папки Windows.
      if (data && data.error === "no_dialog") return openFsBrowser(initial);
      if (data && data.error) {
        toast(`Окно выбора папки не открылось: ${data.error}`);
      }
      return null; // отмена диалога
    } catch (e) {
      toast(`Окно выбора папки не открылось: ${describeApiError(e)}`);
      return null;
    }
  }

  function setupFsBrowser() {
    const overlay = document.getElementById("fs-browser-overlay");
    document.getElementById("fs-browser-close-btn").addEventListener("click", () => closeFsBrowser(null));
    document.getElementById("fs-browser-cancel-btn").addEventListener("click", () => closeFsBrowser(null));
    document.getElementById("fs-browser-select-btn").addEventListener("click", () => {
      if (!fsState.roots && fsState.current) closeFsBrowser(fsState.current);
    });
    document.getElementById("fs-browser-up-btn").addEventListener("click", () => {
      if (!fsState.roots) fsLoad(fsState.parent || "");
    });
    const goTo = () => fsLoad(document.getElementById("fs-browser-path").value.trim());
    document.getElementById("fs-browser-go-btn").addEventListener("click", goTo);
    document.getElementById("fs-browser-path").addEventListener("keydown", (evt) => {
      if (evt.key === "Enter") {
        evt.preventDefault();
        goTo();
      }
    });
    bindOverlayDismiss(overlay, () => closeFsBrowser(null));
  }

  function setupRegisterModal() {
    const overlay = document.getElementById("register-modal-overlay");
    const form = document.getElementById("register-form");

    document.getElementById("iis-detect-btn").addEventListener("click", () => detectIisSite(form));

    // Заполнить из конфигов / тест / выбор папок / порты по умолчанию.
    document.getElementById("register-probe-btn").addEventListener("click", () => probeInstanceFolder(form));
    document.getElementById("register-test-btn").addEventListener("click", () => runRegisterTest(form));
    document.getElementById("register-engine-clear").addEventListener("click", () => setEngineField(null));
    document.getElementById("register-migrate-btn").addEventListener("click", () => migrateStandSecrets(form));
    form.querySelectorAll("[data-stand-secret]").forEach((btn) => {
      btn.addEventListener("click", () => setStandSecret(form, btn));
    });
    form.querySelectorAll("[data-register-pick]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const input = form.elements.namedItem(btn.dataset.registerPick);
        btn.disabled = true;
        try {
          const path = await pickFolder(input.value.trim());
          if (!path) return;
          input.value = path;
          // Выбрали папку стенда в форме регистрации — сразу читаем её конфиги.
          if (btn.dataset.registerPick === "stand_dir" && registerState.mode === "create") {
            await probeInstanceFolder(form);
          }
        } finally {
          btn.disabled = false;
        }
      });
    });
    // Путь набрали руками: читаем конфиги сами, но только в пустой форме БД —
    // чтобы не затереть уже введённое.
    form.elements.namedItem("stand_dir").addEventListener("change", () => {
      if (registerState.mode === "create" && !form.elements.namedItem("db_host").value.trim()) {
        probeInstanceFolder(form);
      }
    });
    form.elements.namedItem("db_type").addEventListener("change", () => syncDbPortDefault(form));
    form.elements.namedItem("db_password_from_config")
      .addEventListener("change", () => { registerState.dbPwTouched = true; });
    setupFsBrowser();

    document.getElementById("register-stand-btn").addEventListener("click", openRegisterModal);
    // Та же форма, что и по «+ Стенд»: приглашение на пустом реестре —
    // второй вход в то же действие, а не отдельный сценарий.
    const firstStandBtn = document.getElementById("register-first-stand-btn");
    if (firstStandBtn) firstStandBtn.addEventListener("click", openRegisterModal);
    const aboutLicenseLink = document.getElementById("about-license-link");
    if (aboutLicenseLink) {
      aboutLicenseLink.addEventListener("click", (evt) => {
        evt.preventDefault();
        selectSettingsPane("license");
      });
    }
    document.getElementById("register-modal-close-btn").addEventListener("click", closeRegisterModal);
    document.getElementById("register-modal-cancel-btn").addEventListener("click", closeRegisterModal);
    bindOverlayDismiss(overlay, closeRegisterModal);
    document.addEventListener("keydown", (evt) => {
      // Поверх формы может лежать встроенный выбор папки — Esc закрывает верхнее окно.
      const fsOverlay = document.getElementById("fs-browser-overlay");
      if (evt.key === "Escape" && fsOverlay && !fsOverlay.hidden) {
        closeFsBrowser(null);
        return;
      }
      if (evt.key === "Escape" && !overlay.hidden) closeRegisterModal();
    });

    form.elements.namedItem("transport").addEventListener("change", updateRegisterConditionalFields);
    form.elements.namedItem("host_kind").addEventListener("change", updateRegisterConditionalFields);
    form.elements.namedItem("stand_scheme").addEventListener("change", updateRegisterConditionalFields);
    // переключатель БД и адрес удалённого стенда (схема → verify_tls).
    form.elements.namedItem("has_db").addEventListener("change", updateRegisterConditionalFields);
    form.elements.namedItem("stand_url").addEventListener("input", updateRegisterConditionalFields);
    form.elements.namedItem("public_url").addEventListener("input", updatePublicUrlHint);

    form.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      showRegisterFormError("");
      const submitBtn = document.getElementById("register-modal-submit-btn");
      const httpError = registerHttpFormError(form);
      if (httpError) {
        showRegisterFormError(httpError);
        return;
      }
      const payload = collectRegisterPayload(form);
      const editing = registerState.mode === "edit";
      submitBtn.disabled = true;
      try {
        const data = await apiSend("POST", editing ? "/api/stand/update" : "/api/stand/register", payload);
        // недоступный публичный адрес -- предупреждение: запись сохранена
        const warnings = Array.isArray(data.warnings) ? data.warnings.slice() : [];
        try {
          await saveServerToken(form, data);
        } catch (e) {
          warnings.push(`Токен не сохранён: ${describeApiError(e)}. Повторите через «Изменить».`);
        }
        closeRegisterModal();
        showActionStatus(
          `Стенд ${data.name || payload.name} ${editing ? "обновлён" : "зарегистрирован"}` +
            (warnings.length ? `. ${warnings.join(" ")}` : ""),
          warnings.length > 0
        );
        await refreshStands();
      } catch (e) {
        // 400/409 остаются внутри модалки (не тост-прыжок) — пользователь
        // правит форму, не теряя введённые данные.
        showRegisterFormError(describeApiError(e));
      } finally {
        submitBtn.disabled = false;
      }
    });
  }

  // --- стилизованное подтверждение (замена window.confirm), Promise-обёртка ---
  //
  // Переиспользует разметку/классы модалки "О программе" (единый стиль сайта).
  // Используется для Стоп/Рестарт/Очистить Redis, а также для перезапуска
  // диспетчера с правами администратора — код действий остаётся
  // линейным (await styledConfirm(...)) вместо колбэков. okLabel по умолчанию
  // "Подтвердить" (как было раньше у Стоп/Рестарт/Redis)
  // своё ("Перезапустить"), не меняя остальные вызовы.

  function styledConfirm(title, text, okLabel, details) {
    return new Promise((resolve) => {
      const overlay = document.getElementById("confirm-modal-overlay");
      const okBtn = document.getElementById("confirm-modal-ok-btn");
      const cancelBtn = document.getElementById("confirm-modal-cancel-btn");
      const closeBtn = document.getElementById("confirm-modal-close-btn");

      document.getElementById("confirm-modal-title").textContent = title;
      document.getElementById("confirm-modal-text").textContent = text;
      const more = document.getElementById("confirm-modal-more");
      if (more) {
        more.hidden = !details;
        more.open = false;
        document.getElementById("confirm-modal-more-text").textContent = details || "";
      }
      okBtn.textContent = okLabel || "Подтвердить";
      overlay.hidden = false;
      okBtn.focus();

      function cleanup(result) {
        overlay.hidden = true;
        okBtn.removeEventListener("click", onOk);
        cancelBtn.removeEventListener("click", onCancel);
        closeBtn.removeEventListener("click", onCancel);
        overlay.removeEventListener("click", onOverlayClick);
        overlay.removeEventListener("mousedown", onOverlayMouseDown);
        document.removeEventListener("keydown", onKeydown);
        resolve(result);
      }
      function onOk() {
        cleanup(true);
      }
      function onCancel() {
        cleanup(false);
      }
      let pressStartedOnOverlay = false;
      function onOverlayMouseDown(evt) {
        pressStartedOnOverlay = evt.target === overlay;
      }
      function onOverlayClick(evt) {
        // Закрываем только если нажатие началось на подложке (не выделение
        // текста, отпущенное за пределами окна) — см. bindOverlayDismiss.
        if (evt.target === overlay && pressStartedOnOverlay) cleanup(false);
        pressStartedOnOverlay = false;
      }
      function onKeydown(evt) {
        if (evt.key === "Escape") cleanup(false);
      }

      okBtn.addEventListener("click", onOk);
      cancelBtn.addEventListener("click", onCancel);
      closeBtn.addEventListener("click", onCancel);
      overlay.addEventListener("mousedown", onOverlayMouseDown);
      overlay.addEventListener("click", onOverlayClick);
      document.addEventListener("keydown", onKeydown);
    });
  }

  // --- область статуса действий (тост над таблицей стендов) ---
  //
  // Тост ВСЕГДА гаснет сам: раньше ошибки висели «до следующего действия»
  // и, будучи position:fixed поверх панели инструментов, перехватывали клики
  // по кнопке «Обновить» — из-за чего казалось, что кнопка не реагирует.
  // Теперь: ошибка живёт дольше успеха, но конечное время; есть крестик и
  // закрытие по Escape; сам блок не ловит мышь (pointer-events см. в CSS),
  // клики проходят сквозь него к кнопкам под ним.

  let actionStatusTimer = null;
  const ACTION_STATUS_TTL_OK = 6000;
  const ACTION_STATUS_TTL_ERROR = 20000;

  function hideActionStatus() {
    const el = document.getElementById("action-status");
    if (!el) return;
    el.classList.remove("action-status-visible");
    if (actionStatusTimer) {
      clearTimeout(actionStatusTimer);
      actionStatusTimer = null;
    }
  }

  function showActionStatus(message, isError) {
    const el = document.getElementById("action-status");
    const textEl = document.getElementById("action-status-text") || el;
    textEl.textContent = message;
    el.classList.toggle("action-status-error", !!isError);
    el.classList.toggle("action-status-ok", !isError);
    el.classList.add("action-status-visible");
    if (actionStatusTimer) {
      clearTimeout(actionStatusTimer);
      actionStatusTimer = null;
    }
    actionStatusTimer = setTimeout(
      () => el.classList.remove("action-status-visible"),
      isError ? ACTION_STATUS_TTL_ERROR : ACTION_STATUS_TTL_OK
    );
  }

  function setupActionStatus() {
    const closeBtn = document.getElementById("action-status-close");
    if (closeBtn) closeBtn.addEventListener("click", hideActionStatus);
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape") hideActionStatus();
    });
  }

  // --- бэйджи статуса ---
  //
  // "pending" — пробы ЕЩЁ НЕ выполнялись (ответ на /api/stands?probe=0 либо
  // первый круг фонового опроса на сервере, см. server.py::PENDING_PROBE_STATE).
  // Это принципиально НЕ "unknown": "unknown" — честный результат выполненной
  // проверки («проверять нечем»), а здесь проверки просто ещё не было.

  const PENDING_STATE = "pending";
  const PENDING_LABEL = "проверяется…";

  function badgeClass(state) {
    switch (state) {
      case "ok":
        return "badge badge-ok";
      case "down":
        return "badge badge-down";
      case "skipped":
        return "badge badge-skipped";
      case PENDING_STATE:
        return "badge badge-pending";
      default:
        return "badge badge-unknown";
    }
  }

  function badge(state) {
    const label = state === PENDING_STATE ? PENDING_LABEL : state || "unknown";
    return `<span class="${badgeClass(state)}">${label}</span>`;
  }

  function processBadge(state) {
    const label =
      state === "ok"
        ? "up"
        : state === "down"
        ? "down"
        : state === PENDING_STATE
        ? PENDING_LABEL
        : state || "unknown";
    return `<span class="${badgeClass(state)}">${label}</span>`;
  }

  function valueClass(state) {
    switch (state) {
      case "ok":
        return "value-ok";
      case "down":
        return "value-down";
      case "skipped":
        return "value-skipped";
      case PENDING_STATE:
        return "value-pending";
      default:
        return "value-unknown";
    }
  }

  function escapeHtml(text) {
    const div = document.createElement("div");
    div.textContent = text;
    return div.innerHTML;
  }

  function valueSpan(text, state) {
    return `<span class="value-cell ${valueClass(state)}">${escapeHtml(text)}</span>`;
  }

  // escapeHtml (через textContent) не экранирует кавычки — для значения в
  // атрибуте href этого мало; добавляем экранирование " и '.
  function escapeAttr(text) {
    return escapeHtml(text).replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }

  // Причина отказа пробы, пришедшая с сервера (http.reason / redis.reason,
  //), показывается ровно тем же приёмом, что и
  // process.reason в processCell: подсказка в title. Плюс класс
  // .value-has-reason — тонкий пунктир под значением, чтобы оператор ВООБЩЕ
  // понял, что сюда есть смысл навести мышь (голый title невидим).
  function reasonAttrs(reason) {
    if (!reason) return { cls: "", attr: "" };
    return { cls: " value-has-reason", attr: ` title="${escapeAttr(reason)}"` };
  }

  // Ячейка HTTP: если у стенда есть URL — отдаём кликабельную ссылку
  // (открывается в новой вкладке), иначе — прочерк. Цвет по состоянию пробы.
  //
  // http.reason объясняет `down` (таймаут, отказ соединения, TLS-ошибка с
  // подсказкой «задайте stand_scheme=https») и содержит фактический URL, по
  // которому стучались, — раньше наружу уходило одно неинформативное слово.
  function httpCell(http) {
    const url = http && http.url;
    const cls = valueClass(http && http.state);
    // title вешаем на саму ссылку: href/target/rel не трогаем, клик и открытие
    // в новой вкладке работают как прежде. Прочерк (url пуст) — тоже с title.
    const reason = reasonAttrs(http && http.reason);
    if (!url) {
      return `<span class="value-cell ${cls}${reason.cls}"${reason.attr}>—</span>`;
    }
    // Показываем host:port, а не полный URL: схема и завершающий слэш в колонке
    // одинаковы у всех строк и съедают ширину, из-за которой длинные имена
    // хостов резались многоточием. Полный адрес и причина отказа — в title.
    const title = [url, http && http.reason].filter(Boolean).join(" — ");
    return `<a class="value-cell value-link ${cls}${reason.cls}" href="${escapeAttr(url)}" title="${escapeAttr(title)}" target="_blank" rel="noopener">${escapeHtml(shortHttpLabel(url))}</a>`;
  }

  /** "http://host:5001/" → "host:5001" (полный адрес остаётся в title). */
  function shortHttpLabel(url) {
    try {
      const parsed = new URL(url);
      return parsed.host || url;
    } catch (e) {
      return url;
    }
  }

  // --- чип хостинга и иконка движка БД ---
  //
  // И то и другое — мелкая подпись рядом с уже показанным значением, а не новая
  // колонка: в таблице их семь, восьмая не помещается ни в компактное окно, ни
  // в ноутбучный экран. Поля host_kind/db_type приходят с сервера в /api/stands;
  // когда их нет (старый агент, ответ без этих ключей), подпись просто не
  // рисуется — молча и без «unknown».

  const HOST_KIND_CHIPS = {
    kestrel: [".NET", "Kestrel (.NET)"],
    iis: ["IIS", "IIS"],
    docker: ["Docker", "Docker"],
    k8s: ["K8s", "Kubernetes"],
  };

  const DB_ICONS = {
    postgres:
      '<svg class="db-ico" viewBox="0 0 16 16" aria-hidden="true"><ellipse cx="8" cy="4" rx="5.5" ry="2.2"/><path d="M2.5 4v8c0 1.2 2.5 2.2 5.5 2.2s5.5-1 5.5-2.2V4"/><path d="M2.5 8c0 1.2 2.5 2.2 5.5 2.2s5.5-1 5.5-2.2"/></svg>',
    mssql:
      '<svg class="db-ico" viewBox="0 0 16 16" aria-hidden="true"><rect x="2.5" y="2.5" width="11" height="11" rx="2"/><path d="M5.5 10.5c.5.7 1.3 1 2.3 1 1.3 0 2.2-.6 2.2-1.6 0-2.2-4.3-1-4.3-3.2 0-1 .9-1.7 2.1-1.7.9 0 1.7.4 2.1 1"/></svg>',
  };

  const DB_ENGINE_LABELS = { postgres: "PostgreSQL", mssql: "MS SQL Server" };

  function hostChip(s) {
    const kind = s && s.host_kind;
    const chip = HOST_KIND_CHIPS[kind];
    if (!chip) return "";
    return ` <span class="host-chip" title="Хостинг: ${escapeAttr(chip[1])}">${escapeHtml(chip[0])}</span>`;
  }

  function standNameCell(s) {
    return `<b class="stand-name">${escapeHtml(s.name)}</b>${hostChip(s)}${mcpActiveBadge(s.name)}`;
  }

  /**
   * Бейдж «активен для MCP» у строки стенда: тариф с лимитом проектов,
   * стенд — активный стенд MCP по полю ``stand_lock`` сводки лицензии. Сводка
   * лицензии приходит отдельным опросом; пока её нет — бейджа нет.
   */
  function mcpActiveBadge(name) {
    let snapshot = null;
    try {
      snapshot = lastLicense;
    } catch (e) {
      /* таблица отрисована раньше, чем объявлен снимок лицензии */
    }
    if (!isMcpActiveStand(name, snapshot)) return "";
    const title = licenseStandLockView(snapshot).title;
    return ` <span class="badge badge-mcp-active" title="${escapeAttr(title)}">активен для MCP</span>`;
  }

  /** Стенд ``name`` — активный стенд MCP по ``stand_lock`` сводки лицензии. */
  function isMcpActiveStand(name, snapshot) {
    const lock = snapshot && snapshot.stand_lock;
    if (!lock || typeof lock !== "object" || !lock.pinned) return false;
    return Array.isArray(lock.active) && lock.active.indexOf(name) >= 0;
  }

  /**
   * Строка «Активный стенд MCP» экрана лицензии: поле ``stand_lock``
   * сводки ``setup license-info --json``. На тарифе с лимитом проектов стенды в
   * диспетчере регистрируются без ограничения, но MCP работает только с активным;
   * сменить его — сделать стенд стендом по умолчанию, по квоте смен. Нет поля
   * (тариф без лимита, старый MCP) — строки нет. Возвращает ``{visible, text, title}``.
   */
  function licenseStandLockView(snapshot) {
    const lock = snapshot && snapshot.stand_lock;
    if (!lock || typeof lock !== "object") return { visible: false, text: "", title: "" };
    const names = (Array.isArray(lock.active) ? lock.active : []).filter((n) => !!n);
    const who = !lock.pinned
      ? "закрепится при первом обращении BPMkit к стенду по умолчанию"
      : (names.length ? names.map((n) => `«${n}»`).join(", ") : "закреплён");
    const max = Number(lock.switches_max) || 0;
    const left = Number(lock.switches_left);
    const days = Number(lock.window_days) || 30;
    const hours = Number(lock.min_interval_hours) || 24;
    let next = "смена доступна сейчас";
    if (lock.next_switch_at) {
      const at = new Date(lock.next_switch_at);
      const time = Number.isNaN(at.getTime()) ? "" :
        ` ${String(at.getHours()).padStart(2, "0")}:${String(at.getMinutes()).padStart(2, "0")}`;
      next = `следующая — не раньше ${formatDate(lock.next_switch_at)}${time}`;
    }
    const quota = max
      ? `смен осталось ${Number.isFinite(left) ? left : "—"} из ${max} за ${days} дн., ${next}`
      : "";
    const title = "Тариф с лимитом проектов: стенды в диспетчере регистрируются без " +
      "ограничения, но BPMkit работает только с активным стендом. Сменить активный стенд — " +
      "сделать нужный стенд стендом по умолчанию" +
      (max ? ` (не чаще раза в ${hours} ч и не более ${max} раз за ${days} дн.)` : "") + ".";
    return { visible: true, text: quota ? `${who} · ${quota}` : who, title };
  }

  const REMOTE_HTTP_TITLE =
    "Удалённый стенд без агента: известен только веб-адрес. Состояние — по HTTP-пробе; " +
    "управление процессом, БД и Redis недоступны.";

  // Из "https://host:443" (или голого host) делает host для колонки транспорта:
  // в неё не помещается полный URL, а нужен ответ на вопрос «где стенд живёт».
  function hostOf(value) {
    const text = String(value || "");
    try {
      if (text.includes("://")) return new URL(text).hostname;
    } catch (e) {
      /* мусор в адресе не должен ронять отрисовку строки */
    }
    return text;
  }

  // Колонка «Расположение»: где стенд живёт, словами пользователя, а не значением поля
  // реестра. Пустое поле transport -- локальный стенд (раньше выводилось сырое «local»).
  // Точный тип и адрес -- в подсказке.
  function isRemoteNoAgent(s) {
    return s.transport === "http" || s.transport === "server" || !!s.transport_warning;
  }

  function transportCell(s) {
    const warn = s.transport_warning || "";
    const transport = s.transport || "local";
    if (transport === "server") {
      const url = s.server_url || "";
      const host = url ? hostOf(url) : "";
      const title = `Тип: server (стенд BPMkit Server)` + (url ? `. Адрес сервера: ${url}` : "") +
        ". Локальные проверки и управление процессом недоступны: стендом занимается сервер.";
      return `<span class="transport-value" title="${escapeAttr(title)}">${transportParts("через Server", host)}</span>`;
    }
    if (transport === "http" || warn) {
      const rhost = s.remote_host || (s.http && s.http.url) || "";
      const host = rhost ? hostOf(rhost) : "";
      const url = (s.http && s.http.url) || rhost;
      const title = `Тип: ${warn ? "agent без адреса (читается как http)" : "http"}` +
        (url ? `. Адрес: ${url}` : "") + `. ${REMOTE_HTTP_TITLE}` + (warn ? ` ${warn}` : "");
      const badge = warn
        ? `<span class="transport-badge"><span class="badge badge-warn" title="${escapeAttr(warn)}">запись agent без адреса</span></span>`
        : "";
      return `<span class="transport-value" title="${escapeAttr(title)}">${transportParts("удалённый (веб)", host)}</span>${badge}`;
    }
    if (transport === "agent") {
      const agent = s.agent || (s.process && s.process.agent) || "";
      const host = agent ? hostOf(agent) : "";
      const title = `Тип: agent. Агент: ${agent || "адрес не задан"}`;
      return `<span class="transport-value" title="${escapeAttr(title)}">${transportParts("удалённый (агент)", host)}</span>`;
    }
    if (transport === "local") {
      const url = (s.http && s.http.url) || "";
      const title = `Тип: local (стенд на этой машине)` + (url ? `. Адрес: ${url}` : "");
      return `<span class="transport-value" title="${escapeAttr(title)}">${transportParts("локальный", "")}</span>`;
    }
    return `<span class="transport-value" title="${escapeAttr("Тип: " + transport)}">${transportParts(transport, "")}</span>`;
  }

  /** «вид» и «хост» двумя блочными span: вид — первая строка, хост — вторая с
   * многоточием (полный адрес — в title ячейки). */
  function transportParts(kind, host) {
    const kindHtml = `<span class="transport-kind">${escapeHtml(kind)}</span>`;
    return host
      ? `${kindHtml}<span class="transport-host">${escapeHtml(host)}</span>`
      : kindHtml;
  }

  function dbCell(s) {
    // Имя базы из реестра у стенда без агента — ничем не
    // подтверждённая строка: её состояние никто не проверял. Показывать её
    // цветом пробы значит выдавать запись реестра за факт.
    if (isRemoteNoAgent(s)) {
      return `<span class="value-cell value-skipped" title="${escapeAttr(
        s.transport === "server" ? "стенд BPMkit Server: с этой машины не проверяется" : "не проверяется без агента"
      )}">—</span>`;
    }
    const db = s.db || {};
    const engine = db.type || s.db_type || "";
    const icon = DB_ICONS[engine] || "";
    const label = DB_ENGINE_LABELS[engine] || "";
    const title = label ? ` title="${escapeAttr(label)}"` : "";
    return `<span class="value-cell db-cell ${valueClass(db.state)}"${title}>${icon}${escapeHtml(db.name || "—")}</span>`;
  }

  // Ячейка Redis: показывает НОМЕР базы Redis стенда (тот же, что фигурирует
  // при очистке Redis), цвет — по состоянию пробы. Прочерк, если у стенда
  // Redis не настроен.
  //
  // redis.reason различает «адрес Redis не задан в реестре» и «задан, но
  // недоступен» — раньше обе ситуации выглядели одинаково, с
  // жёстко зашитым «Redis не настроен у стенда». Этот текст остался фолбэком
  // на случай ответа без reason (старый агент или снапшот без проб).
  function redisCell(redis, stand) {
    if (stand && isRemoteNoAgent(stand)) {
      return `<span class="value-cell value-skipped" title="${escapeAttr(
        stand.transport === "server" ? "стенд BPMkit Server: с этой машины не проверяется" : "не проверяется без агента"
      )}">—</span>`;
    }
    const num = redis && redis.number;
    const reason = reasonAttrs(redis && redis.reason);
    if (num === null || num === undefined) {
      const title = (redis && redis.reason) || "Redis не настроен у стенда";
      return `<span class="value-cell value-muted${reason.cls}" title="${escapeAttr(title)}">—</span>`;
    }
    const title = (redis && redis.reason) || "Номер базы Redis";
    return `<span class="value-cell ${valueClass(redis.state)}${reason.cls}" title="${escapeAttr(title)}">${escapeHtml(String(num))}</span>`;
  }

  // --- иконки действий (инлайн-SVG, без внешних шрифтов/CDN) ---

  const ICON_PLAY =
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="currentColor"><path d="M4 2.5v11l9-5.5-9-5.5z"/></svg>';
  const ICON_STOP =
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="currentColor"><rect x="3.5" y="3.5" width="9" height="9" rx="1"/></svg>';
  const ICON_RESTART =
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"><path d="M13.2 8A5.2 5.2 0 1 1 10.9 3.6"/><path d="M13.4 2.6v3.4h-3.4"/></svg>';
  // Корзина ("очистить") — кнопка "Очистить Redis". Форма отличима от прочих
  // трёх (play/stop/restart), чтобы её не путали по силуэту.
  const ICON_EDIT =
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M10.6 2.6l2.8 2.8"/><path d="M2.5 13.5l.6-3 7.5-7.5 2.4 2.4-7.5 7.5-3 .6z"/></svg>';
  const ICON_REDIS_CLEAR =
    '<svg viewBox="0 0 16 16" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4.2h10"/><path d="M6.4 4.2V2.9c0-.4.3-.7.7-.7h1.8c.4 0 .7.3.7.7v1.3"/><path d="M4.6 4.2l.6 8.2c.05.7.6 1.2 1.3 1.2h3c.7 0 1.25-.5 1.3-1.2l.6-8.2"/><path d="M6.7 6.6v4.3M9.3 6.6v4.3"/></svg>';

  // --- клиентское состояние "стенд запускается" (см. onStandAction/checkStartingTransitions) ---
  //
  // POST /start только ЗАПУСКАЕТ процесс — он ещё прогревается (dotnet/
  // компиляция схем занимают ~10-40с, иногда дольше), поэтому "Стенд запущен"
  // пишем только по факту готовности (http.state === "ok" на очередном
  // опросе), а не сразу после ответа POST.
  //
  // ВАЖНО: пока стенд в состоянии "starting", TCP-порт ещё может не
  // слушаться — это НОРМА прогрева, а не провал. Раньше клиент ошибочно
  // объявлял "не поднялся" по одному лишь process.state==="down" во время
  // прогрева. Теперь единственный вердикт "успех" — http.state==="ok";
  // единственный вердикт "мягкий провал" — истечение таймаута прогрева
  // (реально упавший процесс пользователь увидит в панели состояния/логах,
  // здесь мы больше не гадаем по process.state).

  const STARTING_SOFT_TIMEOUT_MS = 180000; // 3 минуты — мягкий таймаут прогрева

  const startingStands = new Map(); // name -> timestamp старта (Date.now())
  let lastStandsData = [];
  let fastPollTimer = null;

  function ensureFastPolling() {
    if (fastPollTimer) return;
    fastPollTimer = setInterval(() => {
      if (startingStands.size === 0) {
        clearInterval(fastPollTimer);
        fastPollTimer = null;
        return;
      }
      refreshStands();
    }, 2000);
  }

  function checkStartingTransitions(stands) {
    const now = Date.now();
    stands.forEach((s) => {
      if (!startingStands.has(s.name)) return;
      const httpState = s.http && s.http.state;
      if (httpState === "ok") {
        startingStands.delete(s.name);
        showActionStatus(`Стенд ${s.name} запущен`, false);
        return;
      }
      const startedAt = startingStands.get(s.name);
      if (now - startedAt >= STARTING_SOFT_TIMEOUT_MS) {
        // Мягкий таймаут: не факт провала — стенд может просто долго
        // прогреваться (или быть недоступен по другой причине). Снимаем
        // спиннер, но НЕ объявляем "не поднялся" — реальную картину
        // пользователь увидит в панели "Текущее состояние"/логах.
        startingStands.delete(s.name);
        showActionStatus(
          `Стенд ${s.name} всё ещё запускается — проверьте «Текущее состояние»/логи`,
          false
        );
      }
      // Иначе — прогрев продолжается (process.state==="down" на этом этапе
      // это норма, порт ещё не открыт): оставляем спиннер, вердикт не выносим.
    });
  }

  // Бейдж «вне диспетчера»: стенд жив, но поднят мимо диспетчера (нет живого
  // pidfile), поэтому Стоп/Рестарт по нему потребуют усыновления — см.
  // /api/stands::process.external и onStandAction. Показываем ДО нажатия
  // кнопок, чтобы состояние не выяснялось методом получения отказа.
  const ICON_EXTERNAL_TITLE =
    "Стенд запущен вне диспетчера: pid неизвестен. Стоп/Рестарт спросят подтверждение, " +
    "чтобы взять процесс под управление.";

  /** «проверено N мин назад» по ISO-времени пробы. */
  function checkedAgo(iso) {
    if (!iso) return "";
    const t = new Date(iso).getTime();
    if (Number.isNaN(t)) return "";
    const min = Math.max(0, Math.round((Date.now() - t) / 60000));
    return min < 1 ? "проверено только что" : `проверено ${min} мин назад`;
  }

  /** Код ответа из причины HTTP-пробы («сервер ответил 502») либо "". */
  function httpCode(reason) {
    const m = /ответил\s+(\d{3})/.exec(String(reason || ""));
    return m ? m[1] : "";
  }

  function stateHtml(kind, text, title, sub, href) {
    const label = href
      ? `<a class="value-link" href="${escapeAttr(href)}" target="_blank" rel="noopener">${escapeHtml(text)}</a>`
      : escapeHtml(text);
    return `<span class="state-cell state-${kind}" title="${escapeAttr(title || "")}">` +
      `<span class="state-line"><span class="state-dot" aria-hidden="true"></span>${label}</span>` +
      (sub ? `<span class="state-sub">${escapeHtml(sub)}</span>` : "") + "</span>";
  }

  // Колонка «Состояние»: процесс и HTTP-проба одной фразой (колонки HTTP больше нет).
  // Детали (причина пробы, адрес, pid-источник) -- в подсказке.
  function processCell(s) {
    if (startingStands.has(s.name)) {
      return '<span class="process-starting"><span class="mini-spinner" aria-hidden="true"></span>Запускается…</span>';
    }
    const process = s.process || {};
    const http = s.http || {};
    const servicesDown = Array.isArray(process.services_down) ? process.services_down : [];
    if (servicesDown.length) {
      const title = process.reason ||
        `Остановлены службы IIS (${servicesDown.join(", ")}): поднимите их от имени администратора`;
      return `<span class="badge badge-warn badge-iis-services" title="${escapeAttr(title)}">службы IIS остановлены</span>`;
    }
    const details = [http.url ? `Адрес: ${http.url}` : "", process.reason || "", http.reason || ""]
      .filter(Boolean).join(". ");
    if (http.state === PENDING_STATE && (isRemoteNoAgent(s) || process.state === PENDING_STATE)) {
      return stateHtml("pending", PENDING_LABEL, details);
    }
    if (isRemoteNoAgent(s)) {
      const sub = checkedAgo(s.checked_at);
      if (http.state === "ok") return stateHtml("ok", "отвечает", details, sub, http.url);
      if (http.state === "down") {
        const code = httpCode(http.reason);
        return stateHtml("down", `не отвечает${code ? " " + code : ""}`, details, sub);
      }
      return stateHtml("unknown", "нет данных", details || "проверка ещё не выполнялась", sub);
    }
    let html;
    if (process.state === "ok" && http.state === "ok") {
      html = stateHtml("ok", "работает · сайт отвечает", details, "", http.url);
    } else if (process.state === "ok" && http.state === "down") {
      const code = httpCode(http.reason);
      html = stateHtml("warn", `процесс жив · сайт не отвечает${code ? " " + code : ""}`, details);
    } else if (process.state === "ok") {
      html = stateHtml("ok", "работает", details, "", http.url);
    } else if (process.state === "down" && http.state === "ok") {
      html = stateHtml("warn", "сайт отвечает · процесс не найден", details, "", http.url);
    } else if (process.state === "down") {
      html = stateHtml("idle", "остановлен", details);
    } else if (process.state === PENDING_STATE) {
      html = stateHtml("pending", PENDING_LABEL, details);
    } else {
      html = stateHtml("unknown", "нет данных", details);
    }
    if (process.external) {
      html += ` <span class="badge badge-external" title="${escapeAttr(ICON_EXTERNAL_TITLE)}">вне диспетчера</span>`;
    }
    return html;
  }

  const NO_AGENT_TITLE = "без агента управление процессом недоступно";

  function actionButtons(s) {
    const processState = s.process ? s.process.state : "unknown";
    const isStarting = startingStands.has(s.name);
    // Удалённый стенд без агента: кнопки процесса не «пока серые»,
    // а неприменимы в принципе — активная кнопка, которая ничего не может
    // сделать, и была жалобой владельца.
    const noAgent = isRemoteNoAgent(s);
    const naTitle = s.transport === "server"
      ? "стенд BPMkit Server: управление процессом с этой машины недоступно"
      : NO_AGENT_TITLE;
    const startDisabled = noAgent || processState === "ok" || isStarting;
    const stopDisabled = noAgent || processState === "down";
    const restartDisabled = noAgent || processState === "down";
    const redisNumber = s.redis && s.redis.number;
    const redisKnown = redisNumber !== null && redisNumber !== undefined;
    const redisDisabled = noAgent || !redisKnown;
    const redisTitle = noAgent
      ? naTitle
      : redisKnown
      ? "Очистить Redis"
      : "redis не настроен у стенда";
    const name = escapeHtml(s.name);
    return `
      <button class="icon-btn icon-btn-play" data-action="start" data-name="${name}" title="${escapeAttr(noAgent ? naTitle : "Запустить")}"${startDisabled ? " disabled" : ""}>${ICON_PLAY}</button>
      <button class="icon-btn icon-btn-stop" data-action="stop" data-name="${name}" title="${escapeAttr(noAgent ? naTitle : "Остановить")}"${stopDisabled ? " disabled" : ""}>${ICON_STOP}</button>
      <button class="icon-btn icon-btn-restart" data-action="restart" data-name="${name}" title="${escapeAttr(noAgent ? naTitle : "Перезапустить")}"${restartDisabled ? " disabled" : ""}>${ICON_RESTART}</button>
      <button class="icon-btn icon-btn-redis" data-action="redis-clear" data-name="${name}" title="${escapeHtml(redisTitle)}"${redisDisabled ? " disabled" : ""}>${ICON_REDIS_CLEAR}</button>
      <button class="icon-btn icon-btn-edit" data-action="edit" data-name="${name}" title="Изменить настройки стенда">${ICON_EDIT}</button>
      ${noAgent ? `<button class="icon-btn icon-btn-probe" data-action="probe" data-name="${name}" title="Обновить: проверить стенд сейчас (удалённые проверяются раз в 10 минут)">${ICON_RESTART}</button>` : ""}
    `;
  }

  // --- стенды ---

  let selectedStand = null;

  // Единая точка применения ответа /api/stands (и SSE-события "stands"):
  // отрисовка + подхват интервала автообновления + отметка возраста данных.
  function applyStandsPayload(data) {
    lastStandsData = (data && data.stands) || [];
    applyRefreshInterval(data && data.refresh_interval_sec);
    checkStartingTransitions(lastStandsData);
    renderStands(lastStandsData);
    updateLogsMenuState();
    // Появился (или исчез) стенд с transport=agent — блок параметров демона
    // в настройках должен появиться или спрятаться без перезагрузки страницы.
    // Здесь, а не в refreshStands: применение данных приходит и из SSE.
    updateAgentBlockVisibility(lastStandsData);
    updateSnapshotAge(data);
    updateStatuslineStands(lastStandsData);
    // Список стендов для однократной операции с правами администратора
    // должен обновляться тем же путём — стенды могут появиться,
    // пропасть или сменить host_kind без переоткрытия «О программе».
    populateElevatedOnceStandSelect();
  }

  // Возвращает true, если данные реально обновились (нужно вызывающему,
  // чтобы отличить успех от ошибки — см. refreshStandsWithFeedback).
  async function refreshStands() {
    const errorEl = document.getElementById("stands-error");
    errorEl.textContent = "";
    try {
      const data = await apiGet("/api/stands");
      applyStandsPayload(data);
      setConnStatus(true);
      return true;
    } catch (e) {
      // Сетевой сбой уже подробно описан в баннере — не дублируем длинный
      // текст ещё и в строке тулбара.
      errorEl.textContent = isNetworkError(e) ? "" : `Ошибка обновления: ${describeApiError(e)}`;
      setConnStatus(false, e);
      return false;
    }
  }

  // ПЕРВАЯ ОТРИСОВКА: ?probe=0 — слепок реестра БЕЗ единой сетевой пробы.
  // Ответ приходит за десятки миллисекунд, даже если половина стендов сидит
  // за firewall'ом с DROP, поэтому таблица и индикатор связи появляются сразу
  // (раньше страница висела серой всё время полного опроса). Все пробы в этом
  // ответе имеют состояние "pending" — "проверяется…" в таблице. Полные
  // статусы приезжают вторым запросом либо push'ем через SSE.
  async function firstPaint() {
    try {
      const data = await apiGet("/api/stands?probe=0");
      applyStandsPayload(data);
      setConnStatus(true);
    } catch (e) {
      document.getElementById("stands-error").textContent = isNetworkError(e)
        ? ""
        : `Ошибка обновления: ${describeApiError(e)}`;
      setConnStatus(false, e);
    }
    await refreshStands();
  }

  // Ручное обновление по кнопке — с видимой обратной связью: кнопка
  // блокируется и меняет подпись на «Обновление…», по завершении показывается
  // подтверждение со временем (у автообновления по таймеру этого нет, чтобы не
  // мигать постоянно).
  //
  // Локальный ответ приходит за десятки миллисекунд, поэтому подпись держим
  // минимум MIN_BUSY_MS — иначе смена текста незаметна и кнопка выглядит
  // «мёртвой». Итог показываем ВСЕГДА: успех — подтверждение, ошибку — тост,
  // а не только запись в мелкий #stands-error, которую легко не заметить.
  const MIN_BUSY_MS = 350;

  function sleep(ms) {
    return new Promise((resolve) => setTimeout(resolve, ms));
  }

  async function refreshStandsWithFeedback() {
    const btn = document.getElementById("refresh-stands-btn");
    if (btn.disabled) return;
    // Кнопка стала иконочной, поэтому занятость показывается
    // классом-вращением, а не подменой текста: писать «Обновление…» внутри
    // кнопки 28×28 некуда.
    const startedAt = Date.now();
    btn.disabled = true;
    btn.classList.add("is-busy");
    let ok = false;
    try {
      ok = await refreshStands();
    } finally {
      const elapsed = Date.now() - startedAt;
      if (elapsed < MIN_BUSY_MS) await sleep(MIN_BUSY_MS - elapsed);
      btn.classList.remove("is-busy");
      btn.disabled = false;
    }
    if (ok) {
      showActionStatus(`Список обновлён • ${new Date().toLocaleTimeString()}`, false);
    } else {
      const detail = document.getElementById("stands-error").textContent || "нет связи с хабом";
      showActionStatus(detail, true);
    }
  }

  function renderStands(stands) {
    const tbody = document.getElementById("stands-tbody");
    tbody.innerHTML = "";

    //: счётчик в заголовке таблицы и крупное приглашение вместо
    // пустой таблицы с шапкой колонок.
    const count = document.getElementById("stands-count");
    if (count) count.textContent = stands.length ? ` · ${stands.length}` : "";
    const empty = document.getElementById("stands-empty");
    const table = document.querySelector(".stands-table");
    if (empty) empty.hidden = stands.length > 0;
    if (table) table.hidden = stands.length === 0;
    stands.forEach((s) => {
      const http = s.http || {};
      const redis = s.redis || {};
      const tr = document.createElement("tr");
      tr.dataset.name = s.name;
      if (s.name === selectedStand) tr.classList.add("selected");
      tr.innerHTML = `
        <td>${standNameCell(s)}</td>
        <td class="cell-transport">${transportCell(s)}</td>
        <td>${processCell(s)}</td>
        <td>${dbCell(s)}</td>
        <td>${redisCell(redis, s)}</td>
        <td class="row-actions">${actionButtons(s)}</td>
      `;
      tr.addEventListener("click", (evt) => {
        if (evt.target.closest("button")) return;
        selectStand(s.name);
      });
      tbody.appendChild(tr);
    });

    tbody.querySelectorAll("button[data-action]").forEach((btn) => {
      btn.addEventListener("click", (evt) => {
        evt.stopPropagation();
        if (btn.disabled) return;
        if (btn.dataset.action === "edit") {
          openEditModal(btn.dataset.name);
          return;
        }
        if (btn.dataset.action === "probe") {
          probeStand(btn, btn.dataset.name);
          return;
        }
        onStandAction(btn.dataset.name, btn.dataset.action);
      });
    });
  }

  /** Кнопка «Обновить» в строке удалённого стенда: свежая проба мимо редкого опроса. */
  async function probeStand(btn, name) {
    btn.disabled = true;
    btn.classList.add("is-busy");
    try {
      const entry = await apiSend("POST", `/api/stand/${encodeURIComponent(name)}/probe`);
      lastStandsData = lastStandsData.map((item) => (item.name === name ? entry : item));
      renderStands(lastStandsData);
      showActionStatus(`Стенд ${name} проверен`, false);
    } catch (e) {
      showActionStatus(describeApiError(e), true);
      btn.disabled = false;
      btn.classList.remove("is-busy");
    }
  }

  function selectStand(name) {
    selectedStand = name;
    document.querySelectorAll(".stands-table tbody tr").forEach((tr) => {
      tr.classList.toggle("selected", tr.dataset.name === name);
    });
    updateLogsMenuState();
    refreshState();
  }

  // --- подтверждения (стилизованная модалка) + обратная связь по действиям ---

  const _ACTION_LABELS = { start: "старт", stop: "остановка", restart: "рестарт", "redis-clear": "очистка Redis" };

  // --- усыновление стенда, поднятого вне диспетчера ---
  //
  // Сервер на Стоп/Рестарт такого стенда отвечает 409 с описанием найденного
  // процесса (adopt_required + candidate) и НИЧЕГО не убивает. Пользователь
  // видит, что именно предлагается остановить (pid, образ, каталог), и только
  // после явного согласия запрос повторяется с ?force=1. Молчаливого kill нет
  // ни на одной ветке — это требование безопасности, а не UX-украшение.

  function describeCandidate(candidate) {
    if (!candidate) return "";
    const parts = [`PID ${candidate.pid}`];
    if (candidate.image) parts.push(candidate.image);
    const where = candidate.cwd || candidate.exe_path || candidate.cmdline;
    if (where) parts.push(`каталог ${where}`);
    return parts.join(", ");
  }

  async function confirmAdoption(name, action, candidate) {
    const what = action === "restart" ? "перезапустить" : "остановить";
    return styledConfirm(
      "Стенд запущен вне диспетчера",
      `Стенд ${name} поднят не диспетчером. Найден процесс ${describeCandidate(candidate)}. ` +
        `Взять его под управление и ${what}?`
    );
  }

  async function onStandAction(name, action) {
    if (action === "stop") {
      const confirmed = await styledConfirm("Остановка стенда", `Остановить стенд ${name}?`);
      if (!confirmed) return;
    } else if (action === "restart") {
      const confirmed = await styledConfirm("Перезапуск стенда", `Перезапустить стенд ${name}?`);
      if (!confirmed) return;
    } else if (action === "redis-clear") {
      const confirmed = await styledConfirm(
        "Очистка Redis",
        `Очистить Redis стенда ${name}? Это действие необратимо.`
      );
      if (!confirmed) return;
    }

    const errorEl = document.getElementById("stands-error");
    errorEl.textContent = "";

    if (action === "start") {
      // ЧЕСТНЫЙ старт: только сообщаем, что запуск отправлен, "запущен" —
      // только по факту готовности (см. checkStartingTransitions).
      showActionStatus(`Запуск стенда ${name}…`, false);
    } else if (action === "restart") {
      showActionStatus(`Запущен рестарт стенда ${name}`, false);
    }

    try {
      let data;
      try {
        data = await apiSend("POST", `/api/stand/${encodeURIComponent(name)}/${action}`);
      } catch (e) {
        // 409 «нужно усыновление»: спрашиваем и, если согласились, повторяем
        // ровно тот же запрос с ?force=1. Отказ — тихий выход без ошибки.
        const payload = e.data;
        if (!payload || !payload.adopt_required) throw e;
        const confirmed = await confirmAdoption(name, action, payload.candidate);
        if (!confirmed) return;
        data = await apiSend(
          "POST",
          `/api/stand/${encodeURIComponent(name)}/${action}?force=1`
        );
      }
      const pidSuffix = data && typeof data.pid === "number" ? ` (pid ${data.pid})` : "";
      if (action === "start") {
        startingStands.set(name, Date.now());
        renderStands(lastStandsData);
        ensureFastPolling();
      } else if (action === "stop") {
        showActionStatus(`Стенд ${name} остановлен`, false);
      } else if (action === "restart") {
        showActionStatus(`Стенд ${name} перезапущен${pidSuffix}`, false);
      } else if (action === "redis-clear") {
        showActionStatus(data && data.message ? data.message : `Redis стенда ${name} очищен`, false);
      }
      await refreshStands();
      if (name === selectedStand) refreshState();
    } catch (e) {
      // Нехватка прав администратора — не рядовая ошибка: обычный
      // тост/errorEl тут ни при чём, нужен отдельный незакрывающийся блок с
      // выбором «перезапустить диспетчер» / «поднять права на одну операцию».
      if (e && e.data && e.data.elevation_required) {
        showStandElevationError(name, action, describeApiError(e));
        return;
      }
      const label = _ACTION_LABELS[action] || action;
      showActionStatus(`Ошибка (${label} стенда ${name}): ${describeApiError(e)}`, true);
      errorEl.textContent = `Ошибка (${name}/${action}): ${describeApiError(e)}`;
    }
  }

  // --- текущее состояние выбранного стенда (только консоль стенда, source=stand) ---

  async function refreshState() {
    if (!selectedStand) return;
    document.getElementById("state-stand-name").textContent = `(${selectedStand})`;
    try {
      const data = await apiGet(`/api/stand/${encodeURIComponent(selectedStand)}/state?source=stand`);
      document.getElementById("state-output").textContent = data.text || "";
    } catch (e) {
      document.getElementById("state-output").textContent = `Ошибка чтения состояния: ${describeApiError(e)}`;
    }
  }

  // --- "Открыть папку логов" — сплит-кнопка с выбором источника ---
  //
  // У стенда ДВА разных места логов (см. standkit_hub/logs_browser.py):
  // "stand" — логи самого стенда (<stand_dir>/logs, платформа/сборка) и
  // "bpmkit" — логи BPMkit-ПРОЕКТА (scaffold, <docs_folder>/logs, куда
  // пишутся логи разработки). Это разные каталоги — основная кнопка
  // выполняет последний выбранный источник (по умолчанию "stand"), стрелка
  // раскрывает меню с явным выбором. Пункт "Логи BPMkit-проекта"
  // дизейблится, если у выбранного стенда нет logs.bpmkit_available (см.
  // /api/stands — не задан extra["docs_folder"] либо нет папки
  // <docs_folder>/logs).

  let logsFolderSource = "stand";

  async function openLogsFolder(source) {
    if (!selectedStand) return;
    try {
      const data = await apiSend(
        "POST",
        `/api/stand/${encodeURIComponent(selectedStand)}/logs/open-folder?source=${encodeURIComponent(source)}`
      );
      showActionStatus(
        data.message || (data.ok ? "Папка логов открыта." : "Не удалось открыть папку логов."),
        !data.ok
      );
    } catch (e) {
      showActionStatus(`Ошибка открытия папки логов: ${describeApiError(e)}`, true);
    }
  }

  function closeLogsMenu() {
    const menu = document.getElementById("log-folder-menu");
    const toggleBtn = document.getElementById("log-folder-menu-toggle-btn");
    menu.hidden = true;
    toggleBtn.setAttribute("aria-expanded", "false");
  }

  function toggleLogsMenu() {
    const menu = document.getElementById("log-folder-menu");
    const toggleBtn = document.getElementById("log-folder-menu-toggle-btn");
    const willOpen = menu.hidden;
    menu.hidden = !willOpen;
    toggleBtn.setAttribute("aria-expanded", willOpen ? "true" : "false");
  }

  // Дизейблит пункт меню "Логи BPMkit-проекта", если у ВЫБРАННОГО стенда
  // источник bpmkit недоступен (нет extra["docs_folder"] или нет папки
  // <docs_folder>/logs) — см. /api/stands::logs.bpmkit_available. Вызывается
  // после каждого refreshStands() и при смене выбранного стенда, т.к.
  // доступность может измениться между обновлениями (например, после
  // первого запуска разработки в scaffold-проекте).
  function updateLogsMenuState() {
    const bpmkitItem = document.getElementById("log-folder-menu-bpmkit");
    const stand = selectedStand ? lastStandsData.find((s) => s.name === selectedStand) : null;
    const available = Boolean(stand && stand.logs && stand.logs.bpmkit_available);
    bpmkitItem.disabled = !available;
    bpmkitItem.title = available
      ? "Логи BPMkit-проекта"
      : "у стенда не задан docs_folder / нет папки logs";
    // Если ранее выбранный источник стал недоступен — откатываемся на
    // всегда-доступный "stand" по умолчанию.
    if (logsFolderSource === "bpmkit" && !available) {
      logsFolderSource = "stand";
    }
  }

  function setupStatePanel() {
    document.getElementById("log-folder-open-btn").addEventListener("click", () => {
      openLogsFolder(logsFolderSource);
    });
    document.getElementById("log-folder-menu-toggle-btn").addEventListener("click", (evt) => {
      evt.stopPropagation();
      toggleLogsMenu();
    });
    document.querySelectorAll(".split-btn-menu-item").forEach((item) => {
      item.addEventListener("click", (evt) => {
        evt.stopPropagation();
        if (item.disabled) return;
        logsFolderSource = item.dataset.source;
        closeLogsMenu();
        openLogsFolder(logsFolderSource);
      });
    });
    document.addEventListener("click", (evt) => {
      const splitBtn = document.getElementById("log-folder-split-btn");
      if (!splitBtn.contains(evt.target)) closeLogsMenu();
    });
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape") closeLogsMenu();
    });
  }

  // Меню «Справка» в шапке: кукбук BPMkit и кукбук BPMkitStand.
  // Пункты — обычные <a target="_blank">, здесь только раскрытие/закрытие.
  function setHelpMenuOpen(open) {
    const menu = document.getElementById("help-menu");
    const btn = document.getElementById("help-btn");
    if (!menu || !btn) return;
    menu.hidden = !open;
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    btn.classList.toggle("active", open);
  }

  function setupHelpMenu() {
    const wrap = document.getElementById("help-menu-wrap");
    const btn = document.getElementById("help-btn");
    const menu = document.getElementById("help-menu");
    if (!wrap || !btn || !menu) return;
    btn.addEventListener("click", (evt) => {
      evt.stopPropagation();
      setHelpMenuOpen(menu.hidden);
      if (!menu.hidden) {
        const first = menu.querySelector(".help-menu-item");
        if (first) first.focus();
      }
    });
    menu.querySelectorAll(".help-menu-item").forEach((item) => {
      // Ссылка открывается браузером сама; меню просто закрываем.
      item.addEventListener("click", () => setHelpMenuOpen(false));
    });
    document.addEventListener("click", (evt) => {
      if (!wrap.contains(evt.target)) setHelpMenuOpen(false);
    });
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape" && !menu.hidden) {
        setHelpMenuOpen(false);
        btn.focus();
      }
    });
  }

  // Человеческий текст вместо браузерного «Failed to fetch».
  //
  // fetch отвергается TypeError'ом одинаково и когда процесс диспетчера убит,
  // и когда он ещё не поднялся — различить нельзя, поэтому формулировка
  // покрывает оба случая и говорит, что делать. Отдельно разбираем 401: он
  // означает не «нет связи», а «сессия не подтверждена» — типично после
  // полного закрытия браузера (сессионная cookie не пережила) или когда
  // диспетчер перезапустили и он выдал новый токен.
  const OFFLINE_MESSAGE =
    "Нет связи с диспетчером — похоже, он остановлен. Данные в таблице устарели. " +
    "Запустите диспетчер ярлыком на рабочем столе и обновите страницу.";
  const UNAUTHORIZED_MESSAGE =
    "Сессия дашборда не подтверждена — эта вкладка открыта от прежнего запуска диспетчера. " +
    "Запустите диспетчер ярлыком на рабочем столе и откройте дашборд заново.";

  function isNetworkError(e) {
    // TypeError — то, чем fetch отвергается при недоступном сервере. Статус на
    // объекте ошибки проставляет только handleResponse, то есть его наличие
    // означает, что сервер ответил и это не сетевой сбой.
    return e instanceof TypeError && e.status === undefined;
  }

  // Отказ действия в окне «Обновления» — целиком: совет «что нажать» стоит в конце
  // серверного текста, обрезка съедала именно его. Перенос по словам — стилем.
  function setNote(node, text) {
    if (!node) return;
    node.textContent = String(text || "");
    node.title = "";
  }

  function describeApiError(e) {
    if (isNetworkError(e)) return OFFLINE_MESSAGE;
    if (e && e.status === 401) return UNAUTHORIZED_MESSAGE;
    return e && e.message ? e.message : String(e);
  }

  function setConnStatus(ok, error) {
    // Понятный индикатор связи с хабом: цветная точка + короткая подпись.
    // Раньше здесь было одинокое "…" — его путали с неактивным "меню из
    // трёх точек". До первого ответа (см. init/index.html) точка серая и
    // подпись "подключение…"; после первого запроса — зелёная/красная.
    const wrapEl = document.getElementById("conn-status");
    const dotEl = document.getElementById("conn-status-dot");
    const labelEl = document.getElementById("conn-status-label");
    dotEl.classList.remove("conn-status-dot-pending", "conn-status-dot-ok", "conn-status-dot-down");
    dotEl.classList.add(ok ? "conn-status-dot-ok" : "conn-status-dot-down");
    labelEl.textContent = ok ? "онлайн" : "нет связи";
    wrapEl.title = ok ? "Связь с хабом установлена" : "Нет связи с хабом";

    // Точки в углу мало: пока связи нет, таблица продолжает показывать
    // последний успешный снапшот, и «Работает» из кэша неотличимо от свежего.
    // Поэтому — заметный баннер плюс гашение таблицы через класс на <body>.
    const banner = document.getElementById("offline-banner");
    if (banner) {
      if (ok) {
        banner.hidden = true;
      } else {
        document.getElementById("offline-banner-text").textContent = describeApiError(error);
        banner.hidden = false;
      }
    }
    document.body.classList.toggle("hub-offline", !ok);
  }

  // --- интервал автообновления ---
  //
  // Значение приезжает С СЕРВЕРА в каждом ответе /api/stands и в SSE-событии
  // (HubConfig.refresh_interval_sec). Раньше здесь стояла константа 10000, а
  // одноимённое поле формы настроек ни на что не влияло. Теперь изменение
  // применяется без перезагрузки страницы: старый таймер снимается через
  // clearInterval и заводится новый.

  const DEFAULT_REFRESH_INTERVAL_SEC = 10;
  // Нижняя граница — зеркало poller.MIN_POLL_INTERVAL_SEC на сервере: чаще
  // опрашивать всё равно нечего, снапшот обновляется не быстрее.
  const MIN_REFRESH_INTERVAL_SEC = 2;

  let refreshIntervalMs = DEFAULT_REFRESH_INTERVAL_SEC * 1000;
  let backgroundTimer = null;

  function backgroundTick() {
    // Пока жив SSE, список стендов приходит push'ем — дёргать /api/stands
    // таймером незачем. Остальное (локальный агент, панель состояния) через
    // SSE не ходит и обновляется по таймеру всегда.
    if (!sseHealthy) refreshStands();
    refreshAgentStatus();
    refreshRemoteStatus();
    if (selectedStand) refreshState();
    // Канал обновлений опрашивается, только когда его окно открыто: тики у него
    // редкие (часы и сутки), и дёргать статус в фоне ради закрытого диалога —
    // расход впустую. Бейдж на кнопке шапки при этом не теряется: он зажигается
    // первым запросом при загрузке и после каждого действия.
    if (companionAvailable && updatesDialogIsOpen()) {
      refreshCompanionStatus({ quiet: true });
    }
  }

  function restartBackgroundTimer() {
    if (backgroundTimer !== null) {
      clearInterval(backgroundTimer);
      backgroundTimer = null;
    }
    backgroundTimer = setInterval(backgroundTick, refreshIntervalMs);
  }

  function applyRefreshInterval(seconds) {
    const parsed = Number(seconds);
    if (!Number.isFinite(parsed) || parsed <= 0) return;
    const ms = Math.max(MIN_REFRESH_INTERVAL_SEC, parsed) * 1000;
    if (ms === refreshIntervalMs && backgroundTimer !== null) return;
    refreshIntervalMs = ms;
    restartBackgroundTimer();
  }

  // --- возраст снапшота ---
  //
  // Хаб отдаёт не «живой» опрос, а снапшот фонового поллера с отметкой
  // времени (generated_at/age_sec). Честно показываем возраст — но ТОЛЬКО
  // когда он о чём-то говорит: пробы ещё не выполнялись либо снапшот старше
  // двух периодов обновления (значит, фоновый опрос буксует). В норме
  // элемент пуст и не отвлекает.

  function formatAge(sec) {
    const whole = Math.round(sec);
    if (whole < 60) return `${whole} с`;
    const minutes = Math.round(whole / 60);
    if (minutes < 60) return `${minutes} мин`;
    return `${Math.round(minutes / 60)} ч`;
  }

  function updateSnapshotAge(data) {
    const el = document.getElementById("stands-age");
    if (!el) return;
    if (data && data.probed === false) {
      el.textContent = "статусы проверяются…";
      el.title = "Показан слепок реестра, пробы ещё выполняются";
      return;
    }
    const age = data ? Number(data.age_sec) : NaN;
    if (!Number.isFinite(age)) {
      el.textContent = "";
      el.title = "";
      el.classList.remove("stands-age-stale");
      return;
    }
    //: раньше строка молчала, пока данные не устареют вдвое, и
    // пользователь не видел НИКАКОГО признака, что список обновляется сам, —
    // отсюда и впечатление, что без кнопки «Обновить» таблица мёртвая.
    // Теперь возраст показывается всегда; «устарело» лишь подсвечивается.
    const stale = age > (refreshIntervalMs / 1000) * 2;
    el.textContent = `обновлено ${formatAge(age)} назад`;
    el.title = stale
      ? "Фоновый опрос давно не обновлял снапшот состояния стендов"
      : "Список обновляется автоматически";
    el.classList.toggle("stands-age-stale", stale);
  }

  // --- поток обновлений (SSE) ---
  //
  // GET /api/events (text/event-stream) — сервер сам присылает новый снапшот,
  // как только фоновый поллер его собрал. EventSource не умеет слать
  // кастомные заголовки, поэтому авторизация идёт по той же сессионной
  // HttpOnly-cookie, что и у обычных GET /api/* — второго механизма токенов
  // не заводим (см. шапку файла). credentials для same-origin EventSource
  // отправляются по умолчанию.
  //
  // Обрыв — штатная ситуация: браузер переподключается сам (сервер шлёт
  // "retry: 5000"), а до восстановления список обновляет резервный таймер.
  // Если поток не поднимается подряд SSE_MAX_FAILURES раз (сервер без
  // фонового опроса отвечает 503, прокси режет event-stream) — закрываем его
  // совсем и честно живём на опросе.

  const SSE_MAX_FAILURES = 3;

  let eventSource = null;
  let sseHealthy = false;
  let sseFailures = 0;

  function setupEventStream() {
    if (typeof EventSource === "undefined") return;
    let source;
    try {
      source = new EventSource("/api/events");
    } catch (e) {
      return;
    }
    eventSource = source;

    source.addEventListener("open", () => {
      sseFailures = 0;
      sseHealthy = true;
    });

    source.addEventListener("stands", (evt) => {
      let data = null;
      try {
        data = JSON.parse(evt.data);
      } catch (e) {
        return;
      }
      sseFailures = 0;
      sseHealthy = true;
      document.getElementById("stands-error").textContent = "";
      applyStandsPayload(data);
      setConnStatus(true);
    });

    source.addEventListener("error", () => {
      sseHealthy = false;
      sseFailures += 1;
      if (sseFailures >= SSE_MAX_FAILURES) {
        source.close();
        if (eventSource === source) eventSource = null;
      }
    });

    // Уход со страницы освобождает поток ThreadingHTTPServer на сервере, а не
    // ждёт, пока heartbeat упрётся в закрытый сокет.
    window.addEventListener("pagehide", () => {
      source.close();
      sseHealthy = false;
    });
  }

  // --- права администратора ---
  //
  // Управление стендами IIS идёт через appcmd.exe, а он без прав
  // администратора не работает В ПРИНЦИПЕ (не читает даже собственную
  // конфигурацию). Раньше пользователь узнавал об этом из ошибки после клика
  // «Старт», а совет «запустите диспетчер от имени администратора» было не
  // так просто выполнить: повторный запуск ярлыка видел уже работающий
  // экземпляр на том же порту и просто открывал браузер на нём.

  // Клиентский дедлайн ожидания ≥ серверного TTL заявки на elevation (180с,
  // см.) — иначе клиент сдаётся раньше, чем сервер сам
  // признал заявку истёкшей, и показывает "не дождались" при живом ожидании.
  const RESTART_WAIT_MS = 200000;
  const RESTART_POLL_MS = 1000;
  const ELEVATED_OP_WAIT_MS = 200000;
  const ELEVATED_OP_POLL_MS = 1000;

  function sleep(ms) {
    return new Promise((resolve) => window.setTimeout(resolve, ms));
  }

  // Общий помост «кнопка занята запросом»: блокирует её на время запроса и
  // возвращает управление в любом терминальном исходе (успех, отказ, ошибка,
  // дедлайн) — без этого повторный клик во время ожидания UAC/операции мог
  // бы отправить второй такой же запрос.
  function setElevationButtonBusy(btn, busy) {
    if (btn) btn.disabled = !!busy;
  }

  // Последний ответ GET /api/hub/elevation — используется и шапкой (щит), и
  // разделом настроек «О программе», и выбором стендов для однократной
  // операции, чтобы не дублировать запрос на каждый из трёх потребителей.
  let lastElevationData = null;

  // Состояние → (data-elev-state, title/aria-label кнопки-щита). Решение
  // владельца 16.09.2026: на Windows щит виден ВСЕГДА, а не только без прав
  // (пересматривает решение 15.09.2026) — цвет и подпись несут сам статус.
  function elevationButtonPresentation(data) {
    if (data.elevated === true) {
      return {
        state: "ok",
        title: "Диспетчер работает с правами администратора",
        label: "Есть права администратора",
      };
    }
    if (data.elevated === false) {
      return {
        state: "bad",
        title: "Нет прав администратора — управление стендами IIS недоступно. "
          + "Нажмите, чтобы перезапустить диспетчер с правами администратора.",
        label: "Нет прав администратора — перезапустить с правами",
      };
    }
    return {
      state: "unknown",
      title: "Не удалось определить права администратора",
      label: "Права администратора не определены",
    };
  }

  async function refreshElevation() {
    const btn = document.getElementById("elevation-btn");
    try {
      const data = await apiGet("/api/hub/elevation");
      lastElevationData = data;
      // supported=false (не Windows) — щита нет вовсе: повышать нечего.
      // На Windows щит виден при любом elevated (true/false/null).
      if (btn) {
        btn.hidden = !(data && data.supported);
        if (data && data.supported) {
          const presentation = elevationButtonPresentation(data);
          btn.dataset.elevState = presentation.state;
          btn.title = presentation.title;
          btn.setAttribute("aria-label", presentation.label);
        }
      }
      updateAboutElevation(data);
      renderUpdatesElevationWarning();
    } catch (e) {
      if (btn) btn.hidden = true;
      updateAboutElevation(null);
    }
  }

  // --- раздел настроек «О программе»: строка «Права диспетчера» + однократная операция ---

  function updateAboutElevation(data) {
    const stateEl = document.getElementById("about-elevation-state");
    const userEl = document.getElementById("about-elevation-user");
    const restartBtn = document.getElementById("about-elevation-restart-btn");
    const onceBlock = document.getElementById("about-elevated-once");
    if (!stateEl) return;
    if (!data) {
      stateEl.textContent = "неизвестно";
      if (userEl) userEl.textContent = "";
      if (restartBtn) restartBtn.hidden = true;
      if (onceBlock) onceBlock.hidden = true;
      return;
    }
    // elevated: true|false|null — null ("неизвестно") приходит, когда ОС не
    // распознана надёжно или запрос к системе сам не выяснил ответ; это НЕ
    // то же самое, что "нет", поэтому не сворачиваем в false.
    stateEl.textContent = data.elevated === true ? "есть" : data.elevated === false ? "нет" : "неизвестно";
    if (userEl) userEl.textContent = data.user ? `(${data.user})` : "";
    if (restartBtn) restartBtn.hidden = !data.can_restart;
    // Однократная операция доступна только там, где вообще есть UAC — на
    // POSIX элевировать пока нечем (elevated-помощник — Windows-механизм).
    if (onceBlock) onceBlock.hidden = !data.supported;
  }

  // Список стендов IIS для селекта однократной операции. Вызывается и из
  // refreshElevation (появление/исчезание блока), и из applyStandsPayload
  // (список стендов может поменяться без переоткрытия «О программе»).
  function populateElevatedOnceStandSelect() {
    const sel = document.getElementById("about-elevated-once-stand");
    const runBtn = document.getElementById("about-elevated-once-run-btn");
    if (!sel) return;
    const iisStands = lastStandsData.filter((s) => s && s.host_kind === "iis");
    sel.innerHTML = iisStands
      .map((s) => `<option value="${escapeAttr(s.name)}">${escapeHtml(s.name)}</option>`)
      .join("");
    sel.disabled = iisStands.length === 0;
    if (runBtn) runBtn.disabled = iisStands.length === 0;
  }

  function showRestartOverlay(text, hint, closable) {
    const overlay = document.getElementById("restart-overlay");
    document.getElementById("restart-overlay-text").textContent = text;
    const hintEl = document.getElementById("restart-overlay-hint");
    hintEl.textContent = hint || "";
    hintEl.hidden = !hint;
    const footer = document.getElementById("restart-overlay-footer");
    if (footer) footer.hidden = !closable;
    overlay.hidden = false;
  }

  function hideRestartOverlay() {
    document.getElementById("restart-overlay").hidden = true;
  }

  function showElevatedOpOverlay(text, closable) {
    const overlay = document.getElementById("elevated-op-overlay");
    document.getElementById("elevated-op-overlay-text").textContent = text;
    const footer = document.getElementById("elevated-op-overlay-footer");
    if (footer) footer.hidden = !closable;
    overlay.hidden = false;
  }

  function hideElevatedOpOverlay() {
    document.getElementById("elevated-op-overlay").hidden = true;
  }

  // Общее сообщение «хаб уже отвечает, но не под нашей сессией» — терминальный
  // исход, который на первой фазе (старый хаб отвечает 401) и на второй (уже
  // отвечает НОВЫЙ хаб, но 401) означает одно и то же: файл передачи сессии
  // протух, либо elevated-процесс поднят под другой учётной записью.
  function showSessionNotMovedOverlay() {
    showRestartOverlay(
      "Диспетчер перезапущен с правами администратора, но сессия не перенеслась.",
      "Откройте дашборд заново — по ярлыку «BPMkit Диспетчер» на рабочем столе.",
      true
    );
  }

  async function waitForHubBack(triggerBtn) {
    const deadline = Date.now() + RESTART_WAIT_MS;
    // Пока СТАРЫЙ хаб отвечает, он же знает исход запроса UAC (отказ/провал
    // относительно ТОГО restart-elevated, который мы только что отправили,
    // см. GET /api/hub/elevation::restart) — спрашиваем его напрямую вместо
    // того, чтобы гадать по одной лишь потере связи. Как только связь с ним
    // обрывается (старый процесс завершается сам при захвате порта новым,
    // elevated, экземпляром), переключаемся на ожидание
    // нового по /api/version — это и есть исходное поведение перезапуска.
    let oldHubGone = false;
    let sawPending = false;
    while (Date.now() < deadline) {
      await sleep(RESTART_POLL_MS);
      if (!oldHubGone) {
        try {
          const data = await apiGet("/api/hub/elevation");
          const restart = data && data.restart;
          // Новый процесс может занять порт МЕЖДУ двумя опросами (старый
          // остановился, новый поднялся быстрее интервала опроса), и обрыва
          // связи вкладка так и не увидит — отвечать ей будет уже НОВЫЙ хаб
          // с той же сессией. Живьём 16.09.2026: оверлей не закрывался, щит
          // оставался красным, хотя диспетчер уже работал с правами. Признаки
          // нового процесса: права уже есть (перезапуск предлагается только
          // без них) либо исчезло состояние перезапуска, которое старый хаб
          // держал «в ожидании».
          if (data && data.elevated === true) {
            window.location.reload();
            return;
          }
          if (restart && (restart.status === "pending" || restart.status === "requesting")) {
            sawPending = true;
          } else if (sawPending && !restart) {
            window.location.reload();
            return;
          }
          if (restart && restart.status === "refused") {
            setElevationButtonBusy(triggerBtn, false);
            showRestartOverlay(
              restart.message || "Повышение прав не подтверждено — диспетчер продолжает работать без них.",
              "",
              true
            );
            return;
          }
          if (restart && restart.status === "failed") {
            setElevationButtonBusy(triggerBtn, false);
            showRestartOverlay(
              restart.message || "Перезапуск диспетчера с правами администратора не удался.",
              "",
              true
            );
            return;
          }
          // restart.status === "requesting" | "pending" (или сам ответ ещё
          // не в курсе) — старый хаб всё ещё жив и ждёт вместе с нами.
          continue;
        } catch (e) {
          if (e && e.status === 401) {
            // Хаб уже отвечает (значит, это уже НОВЫЙ процесс), но сессия
            // не переехала — молчаливый reload дал бы пустую страницу с
            // ошибками, честнее сказать прямо.
            setElevationButtonBusy(triggerBtn, false);
            showSessionNotMovedOverlay();
            return;
          }
          if (isNetworkError(e)) {
            // Старый процесс погас — это ожидаемая фаза, переходим к ожиданию
            // нового (по /api/version, без прежнего сессионного токена — на
            // одном порту он либо тот же самый, либо новый ответит 401 выше).
            oldHubGone = true;
          }
          // Иной статус (например 500) — хаб ещё жив, но не разобрался; не
          // считаем это концом ожидания, пробуем на следующем витке.
        }
      } else {
        try {
          await apiGet("/api/version");
          window.location.reload();
          return;
        } catch (e) {
          if (e && e.status === 401) {
            // Тот же тупик, что и выше, только увиденный уже НА второй фазе
            // (отвечает новый процесс, сессия всё равно не перенеслась).
            setElevationButtonBusy(triggerBtn, false);
            showSessionNotMovedOverlay();
            return;
          }
          // Обрыв связи продолжается — новый процесс ещё не поднялся, ждём дальше.
        }
      }
    }
    setElevationButtonBusy(triggerBtn, false);
    showRestartOverlay(
      "Не дождались перезапуска диспетчера.",
      "Возможно, запрос UAC остался без ответа. Откройте дашборд заново по ярлыку.",
      true
    );
  }

  // Общий сценарий «перезапустить диспетчер с правами администратора»:
  // используется и щитом в шапке, и кнопкой в «О программе», и кнопкой
  // «Перезапустить с правами администратора» в ошибке elevation_required —
  // везде одно и то же подтверждение, один и то же POST, один и тот же оверлей.
  async function restartElevatedFlow(triggerBtn) {
    // Кнопка уже занята предыдущим кликом (двойной клик до того, как она
    // успела дизейблиться, или повторный вызов из другого места разметки,
    // ссылающегося на ту же кнопку) — второй запрос не отправляем.
    if (triggerBtn && triggerBtn.disabled) return;
    setElevationButtonBusy(triggerBtn, true);
    const confirmed = await styledConfirm(
      "Перезапуск с правами администратора",
      "Перезапустить диспетчер с правами администратора? Windows покажет окно с запросом прав — " +
        "подтвердите его. Диспетчер поднимется на том же адресе, страница переподключится сама. " +
        "Запущенные стенды не останавливаются.",
      "Перезапустить"
    );
    if (!confirmed) {
      setElevationButtonBusy(triggerBtn, false);
      return;
    }
    try {
      await apiSend("POST", "/api/hub/restart-elevated");
    } catch (e) {
      setElevationButtonBusy(triggerBtn, false);
      if (e && e.status === 409 && e.data && e.data.cancelled) {
        // Отказ в самом окне UAC — это не ошибка сервера, а явное решение
        // пользователя в системном диалоге; оверлей ожидания тут не нужен,
        // диспетчер и не пытался переехать.
        showActionStatus(
          "Повышение прав не подтверждено — диспетчер продолжает работать без них.",
          true
        );
        return;
      }
      // 409 БЕЗ cancelled (перезапуск уже запрошен кем-то другим, ещё
      // requesting/pending) — это настоящая ошибка, текст отдаёт сервер.
      showActionStatus(
        `Не удалось перезапустить диспетчер с правами администратора: ${describeApiError(e)}`,
        true
      );
      return;
    }
    showRestartOverlay(
      "Подтвердите запрос Windows (UAC), если он ещё открыт. Ждём, пока диспетчер поднимется заново…"
    );
    // Кнопка остаётся занятой на всё ожидание: если исход терминальный
    // (refused/failed/таймаут/сессия не перенеслась), waitForHubBack сама
    // её разблокирует; при успехе страница перезагрузится, и это неважно.
    waitForHubBack(triggerBtn);
  }

  // --- Выход из диспетчера (Д-3) ---
  //
  // Одна и та же функция за кнопкой в шапке и за пунктом в «О программе».
  // Подтверждение обязательно и обязано СНИМАТЬ главный страх: человек видит
  // в таблице живые стенды и справедливо боится погасить их вместе с
  // диспетчером. Они переживут выход (сервер детей не трогает, см.
  // HubHTTPServer.request_self_shutdown) — об этом прямо сказано в тексте.

  async function exitHubFlow(triggerBtn) {
    if (triggerBtn && triggerBtn.disabled) return;
    const confirmed = await styledConfirm(
      "Выход из диспетчера",
      "Закрыть диспетчер стендов? Запущенные стенды продолжат работать — выход останавливает " +
        "только сам диспетчер. Чтобы открыть его снова, запустите ярлык «Диспетчер стендов BPMkit».",
      "Выйти"
    );
    if (!confirmed) return;
    if (triggerBtn) triggerBtn.disabled = true;
    try {
      await apiSend("POST", "/api/hub/shutdown");
    } catch (e) {
      // Обрыв связи ТУТ — штатный исход, а не ошибка: сервер мог закрыть
      // сокет раньше, чем ответ дошёл до вкладки. Раз просили выйти — считаем,
      // что вышли, и показываем прощальный экран.
      if (!isNetworkError(e)) {
        if (triggerBtn) triggerBtn.disabled = false;
        showActionStatus(`Не удалось закрыть диспетчер: ${describeApiError(e)}`, true);
        return;
      }
    }
    showRestartOverlay(
      "Диспетчер закрыт. Запущенные стенды продолжают работать.",
      "Чтобы открыть диспетчер снова, запустите ярлык «Диспетчер стендов BPMkit». Эту вкладку можно закрыть.",
      false
    );
  }

  // --- Перезапуск БЕЗ повышения прав ---
  //
  // Отличается от restartElevatedFlow ровно одним: эндпоинтом (и, как
  // следствие, отсутствием окна UAC). Ожидание возврата — та же waitForHubBack:
  // она не знает и не обязана знать, каким путём поднялся новый процесс.

  async function restartHubFlow(triggerBtn) {
    if (triggerBtn && triggerBtn.disabled) return;
    setElevationButtonBusy(triggerBtn, true);
    const confirmed = await styledConfirm(
      "Перезапуск диспетчера",
      "Перезапустить диспетчер? Он поднимется на том же адресе, страница переподключится сама. " +
        "Запущенные стенды не останавливаются. Права администратора при этом не запрашиваются.",
      "Перезапустить"
    );
    if (!confirmed) {
      setElevationButtonBusy(triggerBtn, false);
      return;
    }
    try {
      await apiSend("POST", "/api/hub/restart");
    } catch (e) {
      setElevationButtonBusy(triggerBtn, false);
      showActionStatus(`Не удалось перезапустить диспетчер: ${describeApiError(e)}`, true);
      return;
    }
    showRestartOverlay("Перезапускаем диспетчер. Ждём, пока он поднимется заново…");
    waitForHubBack(triggerBtn);
  }

  // Сценарий «только эта операция»: без перезапуска диспетчера,
  // одна операция стенда выполняется через elevated-помощника. Используется
  // и из кнопки «Только эту операцию» в ошибке стенда, и из блока «Однократная
  // операция с правами администратора» в «О программе».
  async function runElevatedOp(stand, action, triggerBtn) {
    if (triggerBtn && triggerBtn.disabled) return;
    setElevationButtonBusy(triggerBtn, true);
    let opId;
    try {
      const data = await apiSend("POST", "/api/hub/elevated-op", { stand, action });
      opId = data && data.op_id;
    } catch (e) {
      setElevationButtonBusy(triggerBtn, false);
      if (e && e.status === 409 && e.data && e.data.cancelled) {
        showActionStatus(
          "Повышение прав не подтверждено — диспетчер продолжает работать без них.",
          true
        );
        return;
      }
      // 409 БЕЗ cancelled (та же операция уже запрошена и ждёт исхода) —
      // настоящая ошибка, текст отдаёт сервер.
      showActionStatus(
        `Не удалось выполнить операцию с правами администратора: ${describeApiError(e)}`,
        true
      );
      return;
    }
    showElevatedOpOverlay(
      "Подтвердите запрос Windows (UAC), если он ещё открыт. Выполняем операцию с правами администратора…"
    );
    await pollElevatedOp(opId, stand, triggerBtn);
  }

  async function pollElevatedOp(opId, stand, triggerBtn) {
    if (!opId) {
      hideElevatedOpOverlay();
      setElevationButtonBusy(triggerBtn, false);
      showActionStatus("Диспетчер не вернул идентификатор операции.", true);
      return;
    }
    // Клиентский дедлайн — тот же приём, что у waitForHubBack: без него сбой
    // GET .../elevated-op/<id> (или бесконечный "pending") держал бы кнопку
    // занятой и оверлей открытым вечно.
    const deadline = Date.now() + ELEVATED_OP_WAIT_MS;
    while (Date.now() < deadline) {
      await sleep(ELEVATED_OP_POLL_MS);
      let data;
      try {
        data = await apiGet(`/api/hub/elevated-op/${encodeURIComponent(opId)}`);
      } catch (e) {
        if (e && e.status === 404) {
          // op_id неизвестен диспетчеру — например, диспетчер перезапускался
          // (тот же процесс или другой) и потерял состояние операции. Ждать
          // дальше бессмысленно: результат не восстановить, это терминальный исход.
          setElevationButtonBusy(triggerBtn, false);
          showElevatedOpOverlay(
            "Диспетчер перезапустился, пока выполнялась операция — результат неизвестен.",
            true
          );
          return;
        }
        if (e && e.status === 401) {
          // Сессия не подтверждена — тоже верный признак, что диспетчер
          // успел перезапуститься; дальше опрашивать нечего.
          setElevationButtonBusy(triggerBtn, false);
          showElevatedOpOverlay(
            "Сессия дашборда не подтверждена — похоже, диспетчер перезапустился. Откройте дашборд заново.",
            true
          );
          return;
        }
        // Сетевой сбой (или иной статус) — не сдаёмся до дедлайна, пробуем
        // ещё раз на следующем витке, оверлей не трогаем.
        continue;
      }
      if (!data || data.status === "pending") continue;
      hideElevatedOpOverlay();
      setElevationButtonBusy(triggerBtn, false);
      if (data.status === "ok") {
        showActionStatus(data.message || "Операция выполнена с правами администратора", false);
        await refreshStands();
        if (stand === selectedStand) refreshState();
      } else {
        // refused (отказ в UAC) / error / expired — во всех трёх случаях
        // операция не выполнена, различие только в тексте от сервера.
        showActionStatus(
          data.message || "Операция с правами администратора не выполнена.",
          true
        );
      }
      return;
    }
    setElevationButtonBusy(triggerBtn, false);
    showElevatedOpOverlay("Не дождались результата операции.", true);
  }

  // --- блок «нет прав» в ошибке действия со стендом (см. onStandAction) ---

  // Контекст незакрытой ошибки elevation_required: какой стенд/действие
  // предложить повторить кнопками «Перезапустить»/«Только эту операцию».
  let pendingElevationOp = null;

  function showStandElevationError(name, action, message) {
    pendingElevationOp = { name, action };
    const el = document.getElementById("stand-elevation-error");
    if (!el) return;
    document.getElementById("stand-elevation-error-text").textContent = message;
    el.hidden = false;
  }

  function hideStandElevationError() {
    const el = document.getElementById("stand-elevation-error");
    if (el) el.hidden = true;
    pendingElevationOp = null;
  }

  function setupStandElevationError() {
    const el = document.getElementById("stand-elevation-error");
    if (!el) return;
    document.getElementById("stand-elevation-error-close").addEventListener("click", hideStandElevationError);
    const restartBtn = document.getElementById("stand-elevation-error-restart-btn");
    restartBtn.addEventListener("click", () => {
      hideStandElevationError();
      restartElevatedFlow(restartBtn);
    });
    const onceBtn = document.getElementById("stand-elevation-error-once-btn");
    onceBtn.addEventListener("click", () => {
      const op = pendingElevationOp;
      hideStandElevationError();
      if (op) runElevatedOp(op.name, op.action, onceBtn);
    });
  }

  function setupElevation() {
    const btn = document.getElementById("elevation-btn");
    // Клик — только когда прав правда нет (перезапуск с правами через UAC).
    // При elevated=true щит просто показывает «всё в порядке» и ведёт в
    // «О программе», ничего не перезапуская; при elevated=null (не
    // определили) кликать нечем — оставляем клик тем же переходом.
    if (btn) {
      btn.addEventListener("click", () => {
        if (lastElevationData && lastElevationData.elevated === false) {
          restartElevatedFlow(btn);
          return;
        }
        // elevated === true (всё в порядке) или null (не определили) —
        // перезапускать нечего, ведём в «О программе».
        openSettings("about");
      });
    }
    const exitBtn = document.getElementById("exit-btn");
    if (exitBtn) exitBtn.addEventListener("click", () => exitHubFlow(exitBtn));
    const skewRestartBtn = document.getElementById("version-skew-restart-btn");
    if (skewRestartBtn) skewRestartBtn.addEventListener("click", () => restartHubFlow(skewRestartBtn));
    const restartOverlayCloseBtn = document.getElementById("restart-overlay-close-btn");
    if (restartOverlayCloseBtn) restartOverlayCloseBtn.addEventListener("click", hideRestartOverlay);
    const elevatedOpOverlayCloseBtn = document.getElementById("elevated-op-overlay-close-btn");
    if (elevatedOpOverlayCloseBtn) elevatedOpOverlayCloseBtn.addEventListener("click", hideElevatedOpOverlay);
    setupStandElevationError();
    setupAboutElevation();
    setupUpdatesElevation();
  }

  // кнопка «Перезапустить с правами администратора» в окне
  // «Обновления» — тот же сценарий перезапуска с повышением, что у щита и
  // «О программе» (перезапуск → повторная установка по кнопке). Отдельная
  // функция, а не кусок длинного setupElevation: тест достаёт её целиком
  // через `_extract_function`, не упираясь в обрезку большой функции.
  function setupUpdatesElevation() {
    const updElevationBtn = document.getElementById("upd-elevation-restart-btn");
    if (updElevationBtn) {
      updElevationBtn.addEventListener("click", () => restartElevatedFlow(updElevationBtn));
    }
  }

  // --- «О программе»: кнопка перезапуска и однократная операция ---

  function setupAboutElevation() {
    const restartBtn = document.getElementById("about-elevation-restart-btn");
    if (restartBtn) restartBtn.addEventListener("click", () => restartElevatedFlow(restartBtn));
    // Д-3 / перезапуск без прав и выход — те же сценарии, что у
    // кнопок в шапке и у плашки рассинхрона версий.
    const plainRestartBtn = document.getElementById("about-restart-btn");
    if (plainRestartBtn) plainRestartBtn.addEventListener("click", () => restartHubFlow(plainRestartBtn));
    const aboutExitBtn = document.getElementById("about-exit-btn");
    if (aboutExitBtn) aboutExitBtn.addEventListener("click", () => exitHubFlow(aboutExitBtn));
    const runBtn = document.getElementById("about-elevated-once-run-btn");
    if (runBtn) {
      runBtn.addEventListener("click", () => {
        const standSel = document.getElementById("about-elevated-once-stand");
        const actionSel = document.getElementById("about-elevated-once-action");
        const stand = standSel && standSel.value;
        const action = actionSel && actionSel.value;
        if (!stand) return;
        runElevatedOp(stand, action, runBtn);
      });
    }
  }

  // --- локальный агент ---

  async function refreshAgentStatus() {
    const el = document.getElementById("agent-status");
    try {
      const data = await apiGet("/api/agent/status");
      el.textContent = data.running ? "запущен" : "остановлен";
    } catch (e) {
      el.textContent = `ошибка: ${describeApiError(e)}`;
    }
  }

  function setupAgentTab() {
    document.getElementById("agent-start-btn").addEventListener("click", async () => {
      const errorEl = document.getElementById("agent-error");
      errorEl.textContent = "";
      try {
        await apiSend("POST", "/api/agent/start");
        await refreshAgentStatus();
      } catch (e) {
        errorEl.textContent = describeApiError(e);
        // Не задан токен управления: показать блок параметров с полем «Токен управления»
        // (он прячется, пока агент не нужен), иначе ошибке не на что сослаться.
        if (/токен управления/i.test(errorEl.textContent)) {
          const adv = byId("settings-agent-advanced");
          if (adv) adv.hidden = false;
          const input = document.querySelector('#settings-form [name="token_ref"]');
          if (input) input.focus();
        }
      }
    });
    document.getElementById("agent-stop-btn").addEventListener("click", async () => {
      const errorEl = document.getElementById("agent-error");
      errorEl.textContent = "";
      try {
        await apiSend("POST", "/api/agent/stop");
        await refreshAgentStatus();
      } catch (e) {
        errorEl.textContent = describeApiError(e);
      }
    });
  }

  // --- удалённый режим MCP (BPMkit.exe serve-http) ---

  const REMOTE_STATE_TEXT = {
    stopped: "остановлен",
    starting: "запускается…",
    running: "работает",
    unresponsive: "процесс жив, порт не отвечает",
  };
  // «Проверяется» и «проверить не удалось» -- не «токена нет».
  const REMOTE_TOKEN_TEXT = {
    absent: "; токен не задан",
    checking: "; токен проверяется…",
    unknown: "; проверить токен не удалось",
  };
  const REMOTE_FIELDS = ["remote_host", "remote_port", "remote_profile", "remote_token_ref"];
  const REMOTE_CHECKS = ["remote_allow_query_token", "remote_autostart"];
  let remoteTokenHint = "";

  function renderRemoteStatus(data) {
    const el = document.getElementById("mcpremote-status");
    if (!el) return;
    let text = REMOTE_STATE_TEXT[data.state] || data.state;
    if (data.state === "running" && data.pid) text += ` (pid ${data.pid}, ${data.host}:${data.port})`;
    if (data.note) text += `; ${data.note}`; // кто поднял сервер, если не диспетчер
    const tokenState = data.token_state || (data.token_present ? "present" : "absent");
    text += REMOTE_TOKEN_TEXT[tokenState] || "";
    el.textContent = text;
    renderRemoteSecretStatus(data.token_ref, tokenState);
    const urlEl = document.getElementById("mcpremote-url");
    if (urlEl) urlEl.textContent = data.url || "";
    const hintEl = document.getElementById("mcpremote-token-hint");
    if (hintEl && data.token_hint) hintEl.textContent = data.token_hint;
    remoteTokenHint = data.token_hint || "";
    const errEl = document.getElementById("mcpremote-error");
    if (errEl && data.log_tail && data.state !== "running" && data.state !== "stopped") {
      errEl.textContent = `журнал: ${data.log_tail}`;
    }
    if (errEl && data.last_error) errEl.textContent = data.last_error;
  }

  // Пометка у поля «Токен доступа» -- из того же ответа, что и строка состояния.
  function renderRemoteSecretStatus(ref, tokenState) {
    const el = document.querySelector('[data-ref-status="remote_token_ref"]');
    const input = document.getElementById("settings-form").elements.namedItem("remote_token_ref");
    if (!el || !input || !ref || input.value !== ref) return;
    paintSecretStatus(el, tokenState);
  }

  function paintSecretStatus(el, state) {
    const [text, color] = {
      present: ["секрет задан", "var(--bpmkit-ok)"],
      absent: ["секрет НЕ задан", "var(--bpmkit-down)"],
      checking: ["проверяется…", ""],
    }[state] || ["проверить не удалось", ""];
    el.textContent = text;
    el.style.color = color;
  }

  // --- автозапуск при входе в Windows (задача Планировщика) ---

  let logonTaskPresent = false;

  function renderLogonTask(data) {
    const el = document.getElementById("mcpremote-logon-status");
    const btn = document.getElementById("mcpremote-logon-btn");
    if (!el || !btn) return;
    if (data.supported === false) {
      el.textContent = "недоступен (только Windows)";
      btn.disabled = true;
      return;
    }
    btn.disabled = false;
    logonTaskPresent = !!data.present;
    if (!data.present) {
      el.textContent = "выключен (задачи нет)";
      btn.textContent = "Включить";
      return;
    }
    let text = "включён (задача есть)";
    if (data.never_run) text += "; ещё не запускалась";
    else if (data.last_run) text += `; последний запуск ${data.last_run}`;
    if (data.up_to_date === false) text += "; настройки изменились — нажмите «Обновить задачу»";
    el.textContent = text;
    btn.textContent = data.up_to_date === false ? "Обновить задачу" : "Выключить";
    logonTaskPresent = data.up_to_date === false ? false : true;
  }

  async function refreshLogonTask() {
    const el = document.getElementById("mcpremote-logon-status");
    if (!el) return;
    try {
      renderLogonTask(await apiGet("/api/remote/logon-task"));
    } catch (e) {
      el.textContent = `ошибка: ${describeApiError(e)}`;
    }
  }

  // Состояние удалённого режима видно только в разделе «MCP-сервер» настроек: на остальных
  // экранах и в свёрнутой вкладке опрос запускал бы BPMkit.exe впустую.
  function remotePaneVisible() {
    const pane = document.querySelector('.settings-pane[data-pane="mcp"]');
    return !document.hidden && currentScene() === "settings" &&
      !!pane && pane.classList.contains("active");
  }

  let remoteStatusBusy = false; // ответ прошлого опроса ещё не пришёл
  let remoteActionBusy = false; // идёт действие кнопки: опрос не перерисовывает его текст

  async function refreshRemoteStatus() {
    const el = document.getElementById("mcpremote-status");
    if (!el || remoteStatusBusy || remoteActionBusy || !remotePaneVisible()) return;
    remoteStatusBusy = true;
    try {
      const data = await apiGet("/api/remote/status");
      if (!remoteActionBusy) {
        renderRemoteStatus(data);
        await refreshLogonTask();
      }
    } catch (e) {
      el.textContent = `ошибка: ${describeApiError(e)}`;
    } finally {
      remoteStatusBusy = false;
    }
  }

  // Сохраняем ТОЛЬКО поля удалённого режима перед запуском: сервер мержит тело поверх
  // текущего конфига, остальные настройки не затрагиваются. Иначе кнопка «Запустить»
  // стартовала бы со старыми значениями, пока форма показывает новые.
  async function saveRemoteFields() {
    const form = document.getElementById("settings-form");
    const payload = {};
    REMOTE_FIELDS.forEach((field) => {
      const input = form.elements.namedItem(field);
      if (!input) return;
      payload[field] = input.type === "number" ? Number(input.value) : input.value;
    });
    REMOTE_CHECKS.forEach((field) => {
      const input = form.elements.namedItem(field);
      if (input) payload[field] = !!input.checked;
    });
    await apiSend("POST", "/api/settings", payload);
  }

  // Правило кнопок копирования: подпись называет, ЧТО копируется, уведомление после
  // нажатия говорит, КУДА это вставить (`done`).
  async function copyText(text, done) {
    try {
      await navigator.clipboard.writeText(text);
      toast(done || "Скопировано");
    } catch (e) {
      window.prompt("Скопируйте:", text);
    }
  }

  // Токен в адресе по HTTP на не-loopback адресе уйдёт по сети открытым текстом.
  function updateRemoteQueryWarning() {
    const form = document.getElementById("settings-form");
    const warn = document.getElementById("mcpremote-query-warn");
    if (!form || !warn) return;
    const hostInput = form.elements.namedItem("remote_host");
    const checkInput = form.elements.namedItem("remote_allow_query_token");
    const host = ((hostInput && hostInput.value) || "").trim().toLowerCase();
    const loopback = host === "" || host === "localhost" || host === "::1" || host === "[::1]" ||
      /^127\./.test(host);
    warn.hidden = !(checkInput && checkInput.checked && !loopback);
  }

  function setupRemoteModeTab() {
    const startBtn = document.getElementById("mcpremote-start-btn");
    if (!startBtn) return;
    const settingsForm = document.getElementById("settings-form");
    ["remote_host", "remote_allow_query_token"].forEach((name) => {
      const input = settingsForm.elements.namedItem(name);
      if (input) {
        input.addEventListener("input", updateRemoteQueryWarning);
        input.addEventListener("change", updateRemoteQueryWarning);
      }
    });
    const errorEl = document.getElementById("mcpremote-error");
    startBtn.addEventListener("click", async () => {
      errorEl.textContent = "";
      startBtn.disabled = true;
      remoteActionBusy = true;
      document.getElementById("mcpremote-status").textContent = "проверяю токен и запускаю…";
      try {
        await saveRemoteFields();
        renderRemoteStatus(await apiSend("POST", "/api/remote/start"));
      } catch (e) {
        errorEl.textContent = describeApiError(e);
      } finally {
        startBtn.disabled = false;
        remoteActionBusy = false;
      }
      refreshRemoteStatus();
    });
    document.getElementById("mcpremote-stop-btn").addEventListener("click", async () => {
      errorEl.textContent = "";
      try {
        renderRemoteStatus(await apiSend("POST", "/api/remote/stop"));
      } catch (e) {
        errorEl.textContent = describeApiError(e);
      }
    });
    document.getElementById("mcpremote-copy-url-btn").addEventListener("click", () => {
      const urlEl = document.getElementById("mcpremote-url");
      if (urlEl && urlEl.textContent) {
        copyText(urlEl.textContent, "Скопирован адрес подключения. Вставьте его в поле адреса (URL) " +
          "сервера MCP в настройках ИИ-хоста; токен хост передаёт заголовком Authorization: Bearer <токен>.");
      }
    });
    document.getElementById("mcpremote-copy-token-hint-btn").addEventListener("click", () => {
      if (remoteTokenHint) {
        copyText(remoteTokenHint, "Скопирована команда создания токена. Выполните её в своём " +
          "терминале (PowerShell или cmd) на этой машине.");
      }
    });
    const logonBtn = document.getElementById("mcpremote-logon-btn");
    if (logonBtn) {
      logonBtn.addEventListener("click", async () => {
        const logonErr = document.getElementById("mcpremote-logon-error");
        logonErr.textContent = "";
        logonBtn.disabled = true;
        try {
          const enable = !logonTaskPresent;
          if (enable) await saveRemoteFields(); // задача строится из сохранённых настроек
          renderLogonTask(await apiSend("POST", "/api/remote/logon-task", { enabled: enable }));
        } catch (e) {
          logonErr.textContent = describeApiError(e);
        } finally {
          logonBtn.disabled = false;
        }
      });
    }
    const genBtn = document.getElementById("mcpremote-generate-token-btn");
    const tokenMsg = document.getElementById("mcpremote-token-msg");
    if (genBtn) {
      genBtn.addEventListener("click", async () => {
        errorEl.textContent = "";
        if (tokenMsg) tokenMsg.textContent = "";
        genBtn.disabled = true;
        remoteActionBusy = true;
        // Первый запуск BPMkit.exe на медленной машине занимает до десятков секунд: пока идёт
        // работа, показываем это, а не молчим (кнопка заблокирована).
        if (tokenMsg) tokenMsg.textContent = "Создаю токен… на медленной машине это может занять до трёх минут.";
        try {
          await saveRemoteFields(); // ссылка на токен берётся из формы
          const data = await apiSend("POST", "/api/remote/token/generate", {});
          renderRemoteStatus(data);
          if (tokenMsg) tokenMsg.textContent = data.message || "Токен создан.";
          await refreshSecretStatuses();
        } catch (e) {
          // «уже задан» -- не поломка: ротация обрывает клиентов, поэтому только осознанно.
          if (tokenMsg) tokenMsg.textContent = "";
          errorEl.textContent = describeApiError(e);
        } finally {
          genBtn.disabled = false;
          remoteActionBusy = false;
        }
        refreshRemoteStatus();
      });
    }
  }

  // --- канал обновлений издателя (окно «Обновления») ---
  //
  // Ядро дашборда ничего не знает о платной редакции: оно спрашивает
  // /api/companion/status и рисует то, что пришло. Свободная редакция отвечает
  // 503 с человеческим текстом — это не ошибка связи, а честный ответ «такой
  // возможности здесь нет».
  //
  // Экран канала свёрнут из вкладки с тремя карточками-«циклами» в одно окно с
  // двумя строками: паттерны и MCP-сервер. Цикл отзыва лицензий из интерфейса
  // убран целиком — он всегда включён и тикает сам; показывать
  // пользователю карточку, у которой нет ни одного его решения, незачем.
  //
  // Значения проставляются ТОЛЬКО через textContent по статичной разметке (см.
  // index.html): в окно едут строки, пришедшие от издателя — описания отказов,
  // номера версий, пути на диске.

  const COMPANION_ACTION_PATHS = {
    sync_patterns: "/api/companion/sync",
    check_update: "/api/companion/check-update",
    stage_update: "/api/companion/stage-update",
    apply_update: "/api/companion/apply-update",
    rollback: "/api/companion/rollback",
    refresh_revocations: "/api/companion/revocations",
    // установщик как артефакт обновления.
    stage_installer: "/api/companion/stage-installer",
    apply_installer: "/api/companion/apply-installer",
    // диспетчер (kind=hub) и скиллы/плагин (kind=skills).
    check_hub: "/api/companion/check-hub",
    stage_hub: "/api/companion/stage-hub",
    apply_hub: "/api/companion/apply-hub",
    check_skills: "/api/companion/check-skills",
    stage_skills: "/api/companion/stage-skills",
    apply_skills: "/api/companion/apply-skills",
    // снять запрет автоматической установки с плохих версий (без сети).
    clear_bad_versions: "/api/companion/clear-bad-versions",
  };

  // Подпись занятой кнопки: «Обновляем…» честнее универсального «Подождите» —
  // человек видит, ЧТО именно сейчас делается его нажатием.
  const COMPANION_ACTION_BUSY = {
    sync_patterns: "Обновляем…",
    check_update: "Проверяем…",
    // ход скачивания MCP виден на самой кнопке «Скачать».
    stage_update: "Скачиваем…",
    apply_update: "Устанавливаем…",
    rollback: "Откатываем…",
    stage_installer: "Скачиваем установщик…",
    apply_installer: "Запускаем установщик…",
    check_hub: "Проверяем…",
    stage_hub: "Скачиваем диспетчер…",
    apply_hub: "Запускаем самообновление…",
    check_skills: "Проверяем…",
    stage_skills: "Скачиваем скиллы/плагин…",
    apply_skills: "Применяем скиллы…",
  };

  const COMPANION_ACTION_DONE = {
    sync_patterns: "Паттерны обновлены",
    check_update: "Проверка обновлений выполнена",
    stage_update: "Новая версия MCP скачана и проверена",
    apply_update: "MCP обновлён",
    rollback: "Откат выполнен",
    stage_installer: "Установщик скачан и проверен",
    apply_installer: "Установщик запущен",
    check_hub: "Проверка выполнена",
    stage_hub: "Диспетчер скачан и проверен",
    apply_hub: "Самообновление запущено",
    check_skills: "Проверка выполнена",
    stage_skills: "Скиллы/плагин скачаны и проверены",
    apply_skills: "Скиллы применены",
    clear_bad_versions: "Эти версии снова могут устанавливаться автоматически",
  };

  // Почему действие сейчас недоступно. Кнопка не прячется — она выключается и
  // объясняется: спрятанная кнопка читается как «функции нет вовсе».
  const COMPANION_ACTION_REASONS = {
    clear_bad_versions: "Запрещённых для автоматической установки версий нет",
    apply_update: "Устанавливать нечего: новая версия ещё не скачана",
    rollback: "Откатываться не на что: канал ещё не устанавливал обновлений на этой машине",
    apply_installer: "Устанавливать нечего: установщик новой версии ещё не скачан — нажмите «Проверить обновления»",
    stage_installer: "Скачать установщик сейчас нельзя",
    apply_hub: "Устанавливать нечего: новая версия диспетчера ещё не скачана — нажмите «Проверить»",
    apply_skills: "Применять нечего: новые скиллы/плагин ещё не скачаны — нажмите «Проверить»",
  };
  const COMPANION_DISABLED_REASON =
    "Канал обновлений выключен в настройках (Настройки → Обновления)";

  // Фоновый опрос статуса канала: статус дешёвый (без запуска CLI), тики
  // канала — часы, поэтому раз в 5 минут достаточно для уведомления.
  const COMPANION_BACKGROUND_POLL_MS = 300000;

  let companionAvailable = true;
  let companionBusy = false;
  let lastCompanionStatus = null;

  function byId(id) {
    return document.getElementById(id);
  }

  function updatesDialogIsOpen() {
    const overlay = byId("updates-overlay");
    return !!(overlay && !overlay.hidden);
  }

  function openUpdatesDialog() {
    const overlay = byId("updates-overlay");
    if (!overlay) return;
    overlay.hidden = false;
    // Справка о библиотеке паттернов на сервере — отдельно и без ожидания.
    refreshPatternsStats();
    // Оба запроса параллельно: платная редакция знает это только ПОСЛЕ ответа
    // /api/companion/status (503 у свободной), self-version отвечает всегда —
    // applyUpdatesEditionView разбирает исход обоих.
    Promise.allSettled([
      refreshCompanionStatus({ quiet: true }),
      refreshSelfVersion({ quiet: true }),
    ]).then(applyUpdatesEditionView);
  }

  function closeUpdatesDialog() {
    const overlay = byId("updates-overlay");
    if (overlay) overlay.hidden = true;
  }

  /** Чип статус-строки: kind — "ok" (зелёный) / "new" (акцентный) / "err"
   * (красный) / null (нейтральный, без класса). `title` — полный текст на
   * случай, когда короткая надпись чипа (например «ошибка») режет смысл. */
  function setChip(id, kind, text, title) {
    const el = byId(id);
    if (!el) return;
    el.hidden = !text;
    if (!text) return;
    el.textContent = text;
    el.className = "upd-chip" + (kind ? ` ${kind}` : "");
    if (title) el.title = title;
    else el.removeAttribute("title");
  }

  /** Какой из двух блоков окна показать: платная редакция (4 канала) или
   * свободная (одна строка «Диспетчер стендов» по PyPI). Решает по факту
   * доступности /api/companion/status (companionAvailable), не по лицензии
   * напрямую — свободная редакция никогда не видит канал издателя вовсе. */
  // «платный» вид окна — только когда канал Companion есть И лицензия
  // действующая. Пакет standkit_companion ставится с pip всем, поэтому одного
  // companionAvailable мало: без лицензии пользователь должен видеть свободный вид
  // (диспетчер по PyPI), а не четыре канала, которые ему не работают.
  /** Сводка лицензии ещё не пришла (холодный CLI): это не «лицензии нет». */
  function licensePending() {
    return lastLicense === null;
  }

  /** Почему о лицензии ещё нельзя судить (или ""): проверка идёт либо не удалась, а прежней
   * удачной сводки нет. Это не «лицензии нет». */
  function licenseUnknownText() {
    if (licensePending()) return "Лицензия проверяется";
    return lastLicense.check_failed && lastLicense.status === "unavailable"
      ? "Не удалось проверить лицензию" : "";
  }

  function licenseChannelOk() {
    const lic = lastLicense || {};
    return lic.edition === "companion" && LICENSE_CHANNEL_STATUSES.indexOf(lic.status) >= 0;
  }

  // лицензия сохранена, но не принимается (истекла / отозвана / не принята) —
  // окно «Обновления» остаётся видимым: найденные каналом «доступна X» и причина
  // блокировки на виду, кнопки действий выключены. Раньше такой вид падал в свободный
  // (только диспетчер по PyPI + замок) и прятал найденное. Без сводки канала
  // (lastCompanionStatus) показывать нечего — тогда прежний свободный вид.
  function updatesLockReason() {
    const lic = lastLicense || {};
    if (lic.edition !== "companion" || LICENSE_CHANNEL_STATUSES.indexOf(lic.status) >= 0) return "";
    const label = (LICENSE_STATE_LABELS[lic.status] || [])[0];
    return label ? `Лицензия ${label}` : "";
  }

  function updatesLocked() {
    return !!companionAvailable && !!lastCompanionStatus && !!updatesLockReason();
  }

  // --- режим обновлений MCP (companion.update_mode) и раскатка ---
  //
  // Переключатель в окне и поле «Настройки → Обновления» — одно значение конфига.
  // Кольцо раскатки показывается, но не меняется (его задают установка и CLI BPMkit).
  // Пауза раскатки — решение издателя «эту версию пока не ставить»: автоматика её
  // не ставит, ручная установка предупреждает (confirmPausedInstall).
  const UPDATE_MODE_SAVED = {
    auto: "Обновления будут устанавливаться автоматически",
    notify: "Обновления будут только скачиваться — установка по вашей кнопке",
    off: "Проверка новых версий MCP выключена",
  };
  let updateModeSaving = false;

  function companionUpdateMode(status) {
    const mode = ((status && status.settings) || {}).update_mode;
    return mode === "auto" || mode === "notify" || mode === "off" ? mode : "notify";
  }

  /** Раскатка версии `version` приостановлена издателем. Сведения о раскатке — про
   * версию `rollout.version`; о другой версии они ничего не говорят. */
  function rolloutPausedFor(status, version) {
    const rollout = releasesBlock(status).rollout;
    if (!rollout || rollout.paused !== true) return false;
    if (!version || !rollout.version) return true;
    return compareVersions(version, rollout.version) === 0;
  }

  /** Ручная установка версии на паузе — только после явного «да» человека. */
  async function confirmPausedInstall(status, version) {
    if (!rolloutPausedFor(status, version)) return true;
    return styledConfirm(
      "Раскатка приостановлена",
      "Издатель приостановил эту версию: возможна проблема. Установить?",
      "Установить всё равно",
      `Раскатка версии ${version || "обновления"} приостановлена; автоматически она не ставится.`
    );
  }

  /** Что нажать после неудачной автоматики — по тем кнопкам, что сейчас есть в окне. */
  function autoEventNextStep(status, event) {
    const rel = releasesBlock(status);
    if (event && event.kind === "rolled_back" &&
        (rel.auto_blocked_versions || rel.bad_versions || []).indexOf(event.from) >= 0) {
      return "для повтора нажмите «Разрешить снова»";
    }
    if (event && event.kind === "install_failed") {
      const view = mcpUpdateView(status);
      if (pendingInstaller(status) || view.install) return "нажмите «Установить»";
      if (rel.update_available && rel.requires_installer) return "нажмите «Скачать установщик»";
      if (view.stage) return `нажмите «${view.stageLabel}»`;
    }
    return "нажмите «Проверить обновления»";
  }

  /** Последнее событие автоматики одной строкой (или пусто). */
  function describeAutoEvent(event, current, next) {
    if (!event || !event.kind) return "";
    const when = event.at ? ` ${describeMoment(event.at)}` : "";
    // неудача версии, которая уже стоит (или старше), -- закрытая история, а не состояние.
    if (["install_failed", "install_deferred", "elevation_required"].indexOf(event.kind) >= 0 &&
        event.to && current && compareVersions(current, event.to) >= 0) {
      return "";
    }
    const from = event.from || "прежней";
    const to = event.to || "новой";
    // событие про версию старше установленной (поставили установщиком/кнопкой) — это
    // история, а не текущее состояние: так и подписываем.
    if (event.to && current && isNewerVersion(current, event.to)) {
      return `Последняя автоматическая установка: версия ${to} (была ${from})${when}; сейчас установлена ${current}`;
    }
    if (event.kind === "applied") return `Автоматически установлена версия ${to} (была ${from})${when}`;
    if (event.kind === "rolled_back") return `Версия ${from} не запустилась и откачена до ${to}${when} — ${next || "нажмите «Проверить обновления»"}`;
    if (event.kind === "install_failed") return `Автоматическая установка версии ${to} не удалась${when} — ${next || "нажмите «Проверить обновления»"}`;
    if (event.kind === "rollback_failed") return `Версия ${from} не запустилась, откатить её не удалось — переустановите BPMkit`;
    if (event.kind === "install_unverified") return `Автоматическую установку версии ${to} не удалось подтвердить${when} — проверьте установку BPMkit`;
    if (event.kind === "install_deferred") return `Установка версии ${to} отложена${when}: файл MCP-сервера был занят`;
    if (event.kind === "elevation_required") return `Версия ${to} не установлена${when}: нужны права администратора — запустите установщик`;
    if (event.kind === "install_started") return `Запущена автоматическая установка версии ${to}${when}`;
    if (event.kind === "install_partial") return `Автоматическая установка версии ${to} не завершилась${when} — поставка смешанная, установка будет повторена`;
    if (event.kind === "manual_rollback") return `Версия ${from} откачена вручную${when} — автоматически не ставится`;
    return "";
  }

  // Почему автоматика сейчас не ставит найденную версию — по последнему исходу
  // (`last_auto_decision`). Пусто — объяснять нечего (поставлено, нет обновления,
  // режим не `auto`, пауза — у паузы своя строка).
  const AUTO_REASON_TEXT = {
    mcp_running: (v) => `Версия ${v} скачана и проверена; установится, когда MCP-сервер не запущен (после выхода из приложения)`,
    ring: (v) => `Версия ${v} скачана; установится, когда наступит срок стабильного кольца`,
    rollout_unknown: (v) => `Версия ${v} скачана; ждём от издателя сведений о раскатке`,
    pending_restart: (v) => `Версия ${v} скачана; установится после перезапуска приложения с уже поставленной версией`,
    busy: () => "Установка отложена: файл MCP занят — повторим позже",
    busy_other_process: () => "Установка отложена: обновление уже идёт в другом процессе",
    installer_running: () => "Установка отложена: установщик ещё работает",
    machine_scope: () => "BPMkit установлен для всех пользователей: обновления скачиваются заранее и ставятся по кнопке",
    settings_unreadable: () => "Настройки канала не прочитаны: обновления скачиваются заранее и ставятся по кнопке",
    bad_version: (v) => `Версия ${v} ранее не запустилась или откачена — автоматически не ставится`,
    install_failed: (v) => `Автоматическая установка версии ${v} не удалась несколько раз — поставьте её кнопкой`,
    version_unknown: () => "Номер новой версии не известен — автоматическая установка пропущена",
    requires_installer: (v) => `Версия ${v} ставится только установщиком, а он не опубликован`,
    artifact_version_mismatch: (v) => `Скачанный файл не совпал с версией ${v} — автоматическая установка пропущена`,
  };

  function describeAutoDecision(decision, current, installerRequired) {
    if (!decision || !decision.reason) return "";
    if (decision.decision === "applied" || decision.decision === "rolled_back") return "";
    // решение про версию, которая уже установлена (или старше), — устарело.
    if (decision.version && current && !isNewerVersion(decision.version, current)) return "";
    // версию ставит установщик: обещание «поставится сама» спорило бы с кнопкой строки MCP.
    if (installerRequired &&
        ["ring", "mcp_running", "rollout_unknown", "pending_restart"].indexOf(decision.reason) >= 0) {
      return "";
    }
    const text = AUTO_REASON_TEXT[decision.reason];
    return text ? text(decision.version || "обновления") : "";
  }

  /** Автоматика ставит только по кнопке: установка «для всех пользователей» или
   * нечитаемые настройки канала (режим `auto` ведёт себя как `notify`). */
  function autoInstallsByButton(status) {
    if (status && status.settings_problem) return true;
    const decision = releasesBlock(status).last_auto_decision;
    return !!(decision && (decision.reason === "machine_scope" || decision.reason === "settings_unreadable"));
  }

  function renderUpdateModeRow(status) {
    const mode = companionUpdateMode(status);
    const select = byId("upd-mode-select");
    if (select && !updateModeSaving && document.activeElement !== select) select.value = mode;
    const rel = releasesBlock(status);
    const paused = byId("upd-paused-note");
    if (paused) {
      const rollout = rel.rollout;
      const show = !!(rollout && rollout.paused === true && rel.update_available);
      paused.hidden = !show;
      paused.textContent = show
        ? `Издатель приостановил раскатку версии ${rollout.version || rel.known_latest || ""}: автоматическая установка отложена`
        : "";
    }
    const eventEl = byId("upd-auto-event");
    if (eventEl) {
      const text = describeAutoEvent(rel.last_auto_event, rel.current_version,
        autoEventNextStep(status, rel.last_auto_event));
      eventEl.hidden = !text;
      eventEl.textContent = text;
      eventEl.title = (rel.last_auto_event || {}).kind === "elevation_required"
        ? "BPMkit установлен для всех пользователей: запустите установщик и согласитесь на запрос прав администратора"
        : "";
    }
    const reasonEl = byId("upd-auto-reason");
    if (reasonEl) {
      let text = mode === "auto" ? describeAutoDecision(rel.last_auto_decision, rel.current_version,
        !!(rel.update_available && rel.requires_installer)) : "";
      if (status && status.settings_problem) text = AUTO_REASON_TEXT.settings_unreadable();
      reasonEl.hidden = !text;
      reasonEl.textContent = text;
    }
    const pendingEl = byId("upd-auto-pending");
    if (pendingEl) {
      const pending = rel.auto_pending_version;
      const since = rel.auto_pending_since ? ` ${describeMoment(rel.auto_pending_since)}` : "";
      pendingEl.hidden = !pending;
      const verified = rel.auto_pending_verified !== false;
      pendingEl.textContent = !pending
        ? ""
        : verified
          ? `Версия ${pending} установлена${since} и ждёт первого рабочего запуска — перезапустите приложение`
          : `Идёт установка версии ${pending}${since} — установщик ещё работает или результат ещё не проверен`;
    }
    const badEl = byId("upd-bad-versions");
    if (badEl) {
      // Только то, что автоматика действительно не ставит: плохие версии и исчерпавшие
      // лимит неудачных запусков (список считает сервер). Одна-две неудачи — не запрет.
      const all = Array.isArray(rel.auto_blocked_versions)
        ? rel.auto_blocked_versions
        : (Array.isArray(rel.bad_versions) ? rel.bad_versions : []);
      badEl.hidden = all.length === 0;
      const textEl = byId("upd-bad-versions-text");
      if (textEl) textEl.textContent = all.length ? `Автоматически не ставятся: ${all.join(", ")}` : "";
    }
  }

  async function saveUpdateMode(mode) {
    if (!UPDATE_MODE_SAVED[mode]) return;
    const errorEl = byId("updates-error");
    if (errorEl) errorEl.textContent = "";
    updateModeSaving = true;
    try {
      await apiSend("POST", "/api/settings", { companion: { update_mode: mode } });
      toast(UPDATE_MODE_SAVED[mode]);
    } catch (e) {
      setNote(errorEl, describeApiError(e));
    } finally {
      updateModeSaving = false;
      await refreshCompanionStatus({ quiet: true });
      if (updatesDialogIsOpen()) applyUpdatesEditionView();
    }
  }

  /** Подвал окна «Обновления». Свободный вид exe-сборки (frozen) НЕ
   * обещает сверку с PyPI — сервер её для exe и не делает. Платный — по режиму
   * обновлений (без статуса канала — текст режима `notify`, как прежде). */
  function updatesFooterText(paid, selfVersion) {
    if (paid) {
      // `typeof` — функция живёт и в песочнице тестов, где состояния окна нет.
      const status = typeof lastCompanionStatus === "undefined" ? null : lastCompanionStatus;
      const mode = ((status && status.settings) || {}).update_mode;
      const rel = status ? releasesBlock(status) : {};
      if (rel.update_available && rel.requires_installer) {
        const view = mcpUpdateView(status);
        const press = view.installInstaller ? " — нажмите «Установить»"
          : view.stageInstaller ? " — нажмите «Скачать установщик»" : "";
        return `Версия ${rel.known_latest || ""} требует установщика BPMkit${press}`;
      }
      if (mode === "auto" && autoInstallsByButton(status)) return "Скачивание — заранее, установка — по вашей кнопке";
      if (mode === "auto") return "Обновления MCP ставятся автоматически; новая версия включится после перезапуска приложения";
      if (mode === "off") return "Проверка новых версий MCP выключена";
      return "Скачивание — заранее, установка — только по вашей кнопке";
    }
    if (selfVersion && selfVersion.mode === "frozen") return "Диспетчер обновляется установщиком BPMkit";
    return "Проверяется по PyPI, без лицензии";
  }

  function applyUpdatesEditionView() {
    const paid = !!companionAvailable && licenseChannelOk();
    // заблокированный вид — те же 4 канала (только чтение) + причина.
    const locked = !paid && updatesLocked();
    // третий вид: о лицензии ещё нельзя судить -- те же каналы без замка, кнопки ждут сводку.
    const unknown = companionAvailable ? licenseUnknownText() : "";
    const pending = !!unknown;
    const showChannels = paid || locked || pending;
    const checkingNote = byId("upd-license-checking");
    if (checkingNote) {
      checkingNote.hidden = !pending;
      checkingNote.textContent = licensePending()
        ? `${unknown}, кнопки станут доступны после проверки.`
        : `${unknown}. Это не значит, что её нет: проверка повторится сама, кнопки станут доступны после неё.`;
    }
    const paidRows = byId("upd-paid-rows");
    const freeRows = byId("upd-free-rows");
    if (paidRows) paidRows.hidden = !showChannels;
    if (freeRows) freeRows.hidden = showChannels;
    const lockBanner = byId("upd-locked-banner");
    if (lockBanner) lockBanner.hidden = !locked;
    const lockReason = byId("upd-locked-reason");
    if (lockReason) {
      lockReason.textContent = locked
        ? `${updatesLockReason()} — установка и скачивание отключены, найденные версии показаны для справки.`
        : "";
    }

    const title = byId("updates-title");
    if (title) title.textContent = showChannels ? "Обновления BPMkit" : "Обновления";

    const footerNote = byId("updates-footer-note");
    if (footerNote) {
      footerNote.textContent = locked
        ? "Канал обновлений заблокирован до восстановления лицензии"
        : pending ? "" : updatesFooterText(paid, lastSelfVersion);
    }
    updateCompanionActions(lastCompanionStatus);
    // правка владельца: кнопка переехала в шапку и теперь несёт SVG-иконку
    // ⟳ — подпись меняет вложенный <span>, не весь textContent кнопки (иначе иконка
    // стирается).
    const checkBtnLabel = byId("updates-check-btn-label");
    // 02.10.2026: подпись одна для обеих редакций.
    if (checkBtnLabel) checkBtnLabel.textContent = "Проверить обновления";
    syncWhatsNewButtons();
    renderUpdatesElevationWarning();

    const checkedAt = byId("updates-checked-at");
    if (checkedAt) {
      if (showChannels) {
        const rel = releasesBlock(lastCompanionStatus);
        checkedAt.textContent = rel.last_check_at ? `проверено ${describeMoment(rel.last_check_at)}` : "";
      } else if (lastSelfVersion && lastSelfVersion.checked_at) {
        checkedAt.textContent = `проверено ${describeMoment(lastSelfVersion.checked_at)}`;
      } else {
        checkedAt.textContent = "";
      }
    }
  }

  // нужны ли права самой установке: каталог установки не пишется без них
  // («для всех», GET /api/hub/elevation) либо тихая установка уже отказала
  // elevation_required, а названная в отказе версия ещё не стоит. При установке
  // «для меня» -- нет.
  function installNeedsAdmin() {
    if (lastElevationData && lastElevationData.install_needs_admin === true) return true;
    const rel = releasesBlock(lastCompanionStatus);
    const event = rel.last_auto_event;
    if (!event || event.kind !== "elevation_required") return false;
    return !(event.to && rel.current_version && !isNewerVersion(event.to, rel.current_version));
  }

  // предупреждение в окне «Обновления», что установке могут
  // понадобиться права администратора, и кнопка перезапуска с ними. Показ
  // решает по ПОСЛЕДНЕМУ ответу GET /api/hub/elevation (lastElevationData),
  // а не по догадке: права нужны установке, их нет и перезапуск возможен.
  function renderUpdatesElevationWarning() {
    const banner = byId("upd-elevation-warning");
    if (!banner) return;
    const data = lastElevationData;
    banner.hidden = !(data && data.elevated === false && data.can_restart && installNeedsAdmin());
  }

  // установке отказано из-за прав: показать плашку, даже если проба каталога
  // установки прав не потребовала.
  function requireUpdatesElevation() {
    if (!lastElevationData) return;
    lastElevationData.install_needs_admin = true;
    renderUpdatesElevationWarning();
  }

  /** «обновлено 2 ч назад» / «обновлено 08.09.2026 13:40» — по возрасту метки. */
  function describeMoment(value) {
    if (!value) return "ещё не было";
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return String(value);
    const ageSec = (Date.now() - parsed.getTime()) / 1000;
    if (ageSec < 90) return "только что";
    if (ageSec < 86400) return `${formatAge(ageSec)} назад`;
    return parsed.toLocaleString("ru-RU");
  }

  function releasesBlock(status) {
    return ((status && status.state) || {}).releases || {};
  }

  function patternsBlock(status) {
    return ((status && status.state) || {}).patterns || {};
  }

  // версии сравниваются ТОЛЬКО посегментно и только на «больше» — зеркало
  // `parse_version`/`compare_versions` из `standkit_companion.releases`. Строковое
  // НЕРАВЕНСТВО (`"1.1.224" !== "1.2.0"`) истинно и тогда, когда известная каналу
  // версия СТАРШЕ установленной, — так бейдж «1» горел при всех четырёх каналах
  // «актуально» (скриншот владельца 28.09.2026).
  function parseVersion(value) {
    let text = String(value == null ? "" : value).trim();
    if (text[0] === "v" || text[0] === "V") text = text.slice(1);
    if (!text) return [];
    return text.split(".").map((chunk) => {
      const m = /^\d+/.exec(chunk.trim());
      return m ? parseInt(m[0], 10) : 0;
    });
  }

  function compareVersions(a, b) {
    const va = parseVersion(a);
    const vb = parseVersion(b);
    const width = Math.max(va.length, vb.length);
    for (let i = 0; i < width; i += 1) {
      const x = va[i] || 0;
      const y = vb[i] || 0;
      if (x !== y) return x > y ? 1 : -1;
    }
    return 0;
  }

  /** `candidate` новее `current` (обе заданы). Пустая любая — не «новее». */
  function isNewerVersion(candidate, current) {
    if (!candidate || !current) return false;
    return compareVersions(candidate, current) > 0;
  }

  /** Есть ли что показать бейджем на кнопке шапки: новая версия или перезапуск. */
  function companionHasNews(status) {
    if (!status) return false;
    const rel = releasesBlock(status);
    if (rel.restart_required) return true;
    // `update_available` — уже посегментное сравнение сервера
    // (`compare_versions`, `standkit_companion.state`). Прежний фолбэк сравнивал
    // known_latest/current_version строкой на неравенство и зажигал бейдж при
    // known_latest СТАРШЕ current_version — известный сервером факт не
    // пересчитываем на глаз (тот же принцип, что renderMcpRow/renderHubRow/
    // renderSkillsRow).
    if (rel.update_available) return true;
    if (rel.staged_version) return true;
    if (pendingInstaller(status)) return true;
    return false;
  }

  // бейдж «есть что поставить» обязан загораться и в свободной
  // редакции (обновление диспетчера по PyPI), и в платной — суммой обеих
  // проверок, а не только канала издателя (companionHasNews).
  function renderUpdatesBadge(status) {
    const news = companionHasNews(status) || !!(lastSelfVersion && lastSelfVersion.update_available);
    const badge = byId("updates-badge");
    if (badge) badge.hidden = !news;
    // фолбэк без разрешения на уведомления — бейдж плюс заголовок вкладки
    // «(1) Диспетчер…»: вкладку видно в панели браузера, даже когда она не активна.
    renderDocumentTitle(news);
  }

  let baseDocumentTitle = null;

  function renderDocumentTitle(news) {
    if (baseDocumentTitle === null) {
      baseDocumentTitle = String(document.title || "").replace(/^\(\d+\)\s*/, "");
    }
    const wanted = news ? `(1) ${baseDocumentTitle}` : baseDocumentTitle;
    if (document.title !== wanted) document.title = wanted;
  }

  // --- установщик как артефакт обновления ---
  //
  // «Установить обновление» не подменяет bpmkit.exe, а ЗАПУСКАЕТ подписанный
  // установщик целиком (MCP + диспетчер + скиллы + документация) тихо. Установщик
  // сам останавливает диспетчер и поднимает его заново — эта страница в этот момент
  // теряет связь, ждёт новый процесс и перезагружается, показывая новую версию.

  const INSTALL_WAIT_MS = 600000; // 10 минут: установка с обновлением скиллов не мгновенна
  const INSTALL_POLL_MS = 2000;
  // Сколько ждать, прежде чем считать «установщик уже завершился, а диспетчер жив»
  // провалом: процесс установщика стартует не мгновенно, и первые секунды его
  // `running` может ещё не отражать.
  const INSTALL_EXIT_GRACE_MS = 15000;
  // Новый диспетчер отвечает, но эта вкладка — от прежней сессии (401). Новый процесс
  // сам открывает дашборд в новой вкладке и ставит cookie сессии; ждём её столько.
  const INSTALL_SESSION_WAIT_MS = 30000;
  const INSTALL_PENDING_KEY = "standkit-install-pending";
  const INSTALL_CLOSE_APPS_NOTE =
    "Закройте Claude Desktop и другие приложения с BPMkit — иначе MCP не заменится.";
  const INSTALL_CLOSE_APPS_DETAILS =
    "Диспетчер остановится и поднимется сам, запущенные стенды продолжат работать; " +
    "эта страница переподключится.";

  function installerBlock(status) {
    return (status && status.installer) || {};
  }

  /** Подготовленный установщик, который ещё есть смысл ставить (его версия — не та,
   * что уже установлена), либо null. */
  function pendingInstaller(status) {
    const staged = installerBlock(status).staged;
    if (!staged || !staged.version) return null;
    const current = releasesBlock(status).current_version || "";
    // установщик той же ИЛИ более старой версии, чем установленная, ставить
    // незачем — только посегментное «больше» (строковое «не равно» держало бы бейдж).
    if (current && !isNewerVersion(staged.version, current)) return null;
    return staged;
  }

  /** Установщик УЖЕ установленной версии MCP, скачанный ради диспетчера из комплекта
   * (самообновление не удалось). В строке MCP не показывается: MCP обновлять незачем. */
  function pendingHubInstaller(status) {
    const staged = installerBlock(status).staged;
    const current = releasesBlock(status).current_version || "";
    return staged && staged.for_hub && staged.version &&
      compareVersions(staged.version, current) === 0 ? staged : null;
  }

  function installerPreviewText(status, staged) {
    const rel = releasesBlock(status);
    const mcpFrom = rel.current_version || "неизвестно";
    const hubFrom = hubVersion || "неизвестно";
    const hubTo = staged.standkit_version || "версия из комплекта установщика";
    return `MCP ${mcpFrom} → ${staged.version}, диспетчер ${hubFrom} → ${hubTo}.`;
  }

  /** Кнопки установщика и предпросмотр «MCP A→B, диспетчер C→D». Фразу состояния пишет
   * renderMcpRow по mcpUpdateView: в строке она одна. */
  function renderInstallerRow(status) {
    const view = mcpUpdateView(status);
    const installBtn = byId("upd-installer-btn");
    if (installBtn) {
      installBtn.hidden = !view.installInstaller;
      if (view.installInstaller && !companionBusy && installBtn.dataset.idleLabel === undefined) {
        // 02.10.2026: версия уже в чипе справа («доступна X») — на кнопке только стрелка к нему.
        installBtn.textContent = "Установить →";
      }
    }
    const stageBtn = byId("upd-installer-stage-btn");
    if (stageBtn) stageBtn.hidden = !view.stageInstaller;

    const preview = byId("upd-installer-preview");
    if (preview) {
      preview.hidden = !view.installInstaller;
      if (view.installInstaller) preview.textContent = installerPreviewText(status, pendingInstaller(status));
    }
  }

  function showInstallOverlay(text, hint, closable, actionLabel, actionHandler, details) {
    const overlay = byId("install-overlay");
    if (!overlay) return;
    byId("install-overlay-text").textContent = text;
    const hintEl = byId("install-overlay-hint");
    hintEl.textContent = hint || "";
    hintEl.hidden = !hint;
    const more = byId("install-overlay-more");
    if (more) {
      more.hidden = !details;
      more.open = false;
      byId("install-overlay-more-text").textContent = details || "";
    }
    const footer = byId("install-overlay-footer");
    if (footer) footer.hidden = !(closable || actionHandler);
    const actionBtn = byId("install-overlay-action-btn");
    if (actionBtn) {
      actionBtn.hidden = !actionHandler;
      if (actionHandler) {
        actionBtn.textContent = actionLabel || "Продолжить";
        actionBtn.onclick = actionHandler;
      }
    }
    overlay.hidden = false;
  }

  function hideInstallOverlay() {
    const overlay = byId("install-overlay");
    if (overlay) overlay.hidden = true;
  }

  /** Опрос хаба ТОЛЬКО cookie сессии, без заголовка токена этой вкладки: после
   * перезапуска токен вкладки устарел, а cookie мог уже обновить новый процесс,
   * открывший дашборд в новой вкладке. "ok" | "unauthorized" | "down".
   * Без предела ожидания принятое, но неотвеченное соединение держало бы оверлей вечно. */
  async function probeHubByCookie() {
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), HUB_FETCH_TIMEOUT_MS);
    try {
      const resp = await fetch("/api/version",
        { credentials: "same-origin", cache: "no-store", signal: abort.signal });
      if (resp.ok) return "ok";
      if (resp.status === 401) return "unauthorized";
      return "down";
    } catch (e) {
      return "down";
    } finally {
      clearTimeout(timer);
    }
  }

  function rememberPendingInstall(status, staged) {
    try {
      sessionStorage.setItem(INSTALL_PENDING_KEY, JSON.stringify({
        mcpFrom: releasesBlock(status).current_version || "",
        mcpTo: staged.version || "",
        hubFrom: hubVersion || "",
        at: Date.now(),
      }));
    } catch (e) {
      // Приватный режим/запрет хранилища — итог просто не будет показан тостом.
    }
  }

  /** После перезагрузки страницы новым диспетчером — сказать, что поменялось. */
  function reportInstallOutcome() {
    let pending = null;
    try {
      pending = JSON.parse(sessionStorage.getItem(INSTALL_PENDING_KEY) || "null");
      sessionStorage.removeItem(INSTALL_PENDING_KEY);
    } catch (e) {
      pending = null;
    }
    if (!pending || !hubVersion) return;
    if (pending.hubFrom && pending.hubFrom === hubVersion) {
      toast(`Диспетчер перезапущен, но его версия прежняя (${hubVersion}) — проверьте журнал установки`);
      return;
    }
    toast(`Обновление установлено: диспетчер ${pending.hubFrom || "?"} → ${hubVersion}` +
      (pending.mcpTo ? `, MCP ${pending.mcpTo}. Если MCP работает в ИИ-хосте, перезапустите его.` : "."));
  }

  async function waitForInstallerRestart(launch) {
    const logHint = launch && launch.log ? `Журнал установки: ${launch.log}` : "";
    showInstallOverlay(
      "Идёт установка обновления — страница переподключится сама.",
      INSTALL_CLOSE_APPS_NOTE,
      false, "", null,
      INSTALL_CLOSE_APPS_DETAILS
    );
    const startedAt = Date.now();
    const deadline = startedAt + INSTALL_WAIT_MS;
    let oldHubGone = false;
    let unauthorizedSince = 0;
    let outcome = { state: "unknown", reason: "" };
    while (Date.now() < deadline) {
      await sleep(INSTALL_POLL_MS);
      if (!oldHubGone) {
        try {
          const st = await apiGet("/api/companion/status");
          const launched = installerBlock(st).launched;
          if (launched && launched.needs_admin) {
            // установки не было: после перезапуска с правами не подводить ей итог.
            try {
              sessionStorage.removeItem(INSTALL_PENDING_KEY);
            } catch (e) {
              // хранилище запрещено — записи там и нет
            }
            showInstallOverlay(
              "Обновление не установлено: нужны права администратора.",
              "Перезапустите диспетчер с правами и нажмите «Установить» ещё раз.",
              true, "Перезапустить с правами администратора",
              () => {
                hideInstallOverlay();
                openUpdatesDialog();
                requireUpdatesElevation();
                restartElevatedFlow(byId("upd-elevation-restart-btn"));
              },
              launched.log ? `Журнал установки: ${launched.log}` : logHint
            );
            return;
          }
          if (launched && launched.running === false && Date.now() - startedAt > INSTALL_EXIT_GRACE_MS) {
            showInstallOverlay(
              "Установщик завершился, а диспетчер не перезапускался — обновление, скорее всего, не установлено.",
              "Закройте Claude Desktop и повторите «Установить».",
              true, "", null,
              "Частая причина — открытый Claude Desktop (MCP-сервер занят). " +
                (launched.log ? `Журнал установки: ${launched.log}` : logHint)
            );
            return;
          }
        } catch (e) {
          // Обрыв связи — старый диспетчер остановлен установщиком: ждём новый.
          // 401 — отвечает уже НОВЫЙ процесс (старая сессия ему не известна).
          if (isNetworkError(e) || (e && e.status === 401)) oldHubGone = true;
        }
        continue;
      }
      const probe = await probeHubByCookie();
      if (probe === "ok") {
        window.location.reload();
        return;
      }
      if (probe === "unauthorized") {
        if (!unauthorizedSince) unauthorizedSince = Date.now();
        // Перезапуск диспетчера — ещё не успех: судим по исходу установки.
        outcome = await readHubUpdateOutcome(launch);
        if (outcome.state === "failed") break;
        if (Date.now() - unauthorizedSince > INSTALL_SESSION_WAIT_MS &&
            outcome.state !== "pending") break;
      }
    }
    if (outcome.state === "failed") {
      // установки не было — после перезагрузки не подводить ей итог как удачной.
      try {
        sessionStorage.removeItem(INSTALL_PENDING_KEY);
      } catch (e) {
        // хранилище запрещено — записи там и нет
      }
      const failedDetails = `Причина: ${outcome.reason || "неизвестна"}. ${logHint}`.trim();
      showInstallOverlay(
        "Обновление не установлено.",
        "Закройте Claude Desktop, откройте диспетчер ярлыком и повторите «Установить».",
        true, "Проверить",
        () => recheckHubAndReload("Обновление не установлено.", failedDetails),
        failedDetails
      );
      return;
    }
    if (unauthorizedSince) {
      if (outcome.state === "ok") {
        showInstallOverlay(
          "Обновление установлено — диспетчер открылся в новой вкладке.",
          "Эту вкладку можно закрыть.",
          true, "", null,
          "Если новой вкладки нет — откройте дашборд ярлыком «BPMkit — диспетчер стендов»."
        );
        return;
      }
      const title = "Диспетчер перезапущен, но установилось ли обновление, неизвестно.";
      const details = ("Откройте диспетчер ярлыком «BPMkit — диспетчер стендов» и проверьте " +
        `версию в «О программе». ${logHint}`).trim();
      showInstallOverlay(title, "Нажмите «Проверить».", true, "Проверить",
        () => recheckHubAndReload(title, details), details);
      return;
    }
    showInstallOverlay(
      "Не дождались перезапуска диспетчера после установки.",
      "Откройте диспетчер ярлыком и проверьте версию в «О программе».",
      true, "", null,
      `Ярлык «BPMkit — диспетчер стендов». ${logHint}`.trim()
    );
  }

  // --- самообновление диспетчера (apply_hub) ---
  //
  // Симметрично installUpdateFlow/waitForInstallerRestart, но проще: сервер
  // (standkit_hub.server::_api_companion_action) отвечает и СРАЗУ ЖЕ завершает
  // текущий процесс (тот же путь, что POST /api/hub/shutdown) — к моменту,
  // когда этот код получает ответ, старый процесс уже уходит, ждать его ухода
  // отдельно незачем (в отличие от установщика, который стартует асинхронно).

  const HUB_SELF_UPDATE_WAIT_MS = 120000; // 2 минуты: копирование exe + запуск
  const HUB_SELF_UPDATE_POLL_MS = 1500;
  const HUB_FETCH_TIMEOUT_MS = 5000; // предел одного опроса диспетчера
  const HUB_APPLY_WAIT_MS = 60000; // предел ответа apply-hub: сервер до ответа проверяет подпись exe

  const HUB_UPDATE_PENDING_KEY = "standkit-hub-update-pending";
  const HUB_SHORTCUT_HINT = "ярлыком «BPMkit — диспетчер стендов»";

  function rememberPendingHubUpdate() {
    try {
      sessionStorage.setItem(HUB_UPDATE_PENDING_KEY, JSON.stringify({ from: hubVersion || "" }));
    } catch (e) {
      // Запрет хранилища — итог после перезагрузки покажет само окно «Обновления».
    }
  }

  /** Исход помощника по билету вкладки: {state: "ok"|"failed"|"pending"|"unknown", reason}.
   * Сессия вкладки после перезапуска недействительна, /api/companion/status ей не
   * ответит. "unknown" — узнать не удалось: говорить об успехе в этом случае нельзя. */
  async function readHubUpdateOutcome(launch) {
    const unknown = { state: "unknown", reason: "" };
    const ticket = (launch && launch.outcome_ticket) || "";
    if (!ticket) return unknown;
    const abort = new AbortController();
    const timer = setTimeout(() => abort.abort(), HUB_FETCH_TIMEOUT_MS);
    try {
      const resp = await fetch("/api/hub/self-update-outcome", {
        signal: abort.signal,
        credentials: "same-origin",
        cache: "no-store",
        headers: { "X-Standkit-Update-Ticket": ticket },
      });
      if (!resp.ok) return unknown;
      const data = await resp.json();
      if (["ok", "failed", "pending"].indexOf(data.state) < 0) return unknown;
      return { state: data.state, reason: String(data.reason || "") };
    } catch (e) {
      return unknown;
    } finally {
      clearTimeout(timer);
    }
  }

  /** Отказ самообновления. Скачать установщик может только вкладка с сессией: кнопка
   * переходит в окно «Обновления», а без сессии — честно говорит, где его открыть. */
  function showHubUpdateFailed(launch, reason) {
    const log = launch && launch.log ? ` Журнал: ${launch.log}.` : "";
    const text = "Обновление диспетчера не удалось.";
    const details = `Причина: ${reason || "неизвестна"}.${log}`;
    const openUpdates = async () => {
      if ((await probeHubByCookie()) === "ok") {
        rememberPendingHubUpdate();
        window.location.reload();
        return;
      }
      showInstallOverlay(text, "Вкладка потеряла связь: откройте диспетчер " +
        `${HUB_SHORTCUT_HINT} → «Обновления».`,
        true, "Обновить установщиком", openUpdates, details);
    };
    showInstallOverlay(text, "Нажмите «Обновить установщиком».", true,
      "Обновить установщиком", openUpdates, details);
  }

  /** «Проверить» после обновления: перезагружать только на живой диспетчер. Иначе
   * вместо дашборда осталась бы страница браузера «соединение отклонено» — без исхода. */
  async function recheckHubAndReload(text, details) {
    if ((await probeHubByCookie()) !== "down") {
      window.location.reload();
      return;
    }
    showInstallOverlay(text,
      `Диспетчер пока не отвечает. Нажмите «Проверить» позже или откройте его ${HUB_SHORTCUT_HINT}.`,
      true, "Проверить", () => recheckHubAndReload(text, details), details);
  }

  async function waitForHubRestart(launch) {
    const logHint = launch && launch.log ? `Журнал: ${launch.log}` : "";
    showInstallOverlay(
      "Диспетчер обновляется — страница переподключится сама.",
      "",
      false, "", null,
      logHint
    );
    rememberPendingHubUpdate();
    const deadline = Date.now() + HUB_SELF_UPDATE_WAIT_MS;
    let unauthorizedSince = 0;
    let downStreak = 0;
    let wentDown = false;
    let outcome = { state: "unknown", reason: "" };
    while (Date.now() < deadline) {
      await sleep(HUB_SELF_UPDATE_POLL_MS);
      const probe = await probeHubByCookie();
      if (probe === "down") {
        // Один сорвавшийся опрос — ещё не обрыв: прежний процесс может быть жив.
        downStreak += 1;
        if (downStreak >= 2) wentDown = true;
        continue;
      }
      downStreak = 0;
      // Ответ сервера — ещё не успех: первые секунды отвечает ПРЕЖНИЙ процесс, а после
      // отказа помощник поднимает прежнюю версию. Судим по исходу помощника.
      outcome = await readHubUpdateOutcome(launch);
      if (outcome.state === "failed") break;
      if (probe === "ok") {
        // Перезагрузка — только на новый живой процесс: его подтверждает исход «ok»
        // (новая версия), а если исход узнать нельзя — виденный обрыв связи. Пока
        // исход «pending», помощник не отчитался, и отвечать может прежний процесс.
        if (outcome.state === "ok" || (outcome.state === "unknown" && wentDown)) {
          window.location.reload();
          return;
        }
        continue;
      }
      // 401: вкладке даётся время получить cookie от новой вкладки диспетчера.
      if (!unauthorizedSince) unauthorizedSince = Date.now();
      if (Date.now() - unauthorizedSince > INSTALL_SESSION_WAIT_MS &&
          outcome.state !== "pending") break;
    }
    if (outcome.state !== "ok" && outcome.state !== "failed") {
      outcome = await readHubUpdateOutcome(launch);
    }
    if (outcome.state === "ok") {
      showInstallOverlay(
        "Диспетчер обновлён и перезапущен — он открылся в новой вкладке.",
        "Эту вкладку можно закрыть.",
        true, "", null,
        `Если новой вкладки нет — откройте диспетчер ${HUB_SHORTCUT_HINT}.`);
      return;
    }
    if (outcome.state === "failed") {
      showHubUpdateFailed(launch, outcome.reason);
      return;
    }
    const title = unauthorizedSince
      ? "Диспетчер перезапущен, но узнать, установилась ли новая версия, не удалось."
      : "Не дождались перезапуска диспетчера — обновился ли он, неизвестно.";
    const details = (`Откройте диспетчер ${HUB_SHORTCUT_HINT}: версия и причина отказа, ` +
      `если она есть, — в окне «Обновления». ${logHint}`).trim();
    showInstallOverlay(
      title,
      "Нажмите «Проверить». Не запускается — запустите установщик BPMkit.",
      true,
      "Проверить",
      () => recheckHubAndReload(title, details),
      details
    );
  }

  /** После перезагрузки страницы — чем кончилось самообновление, начатое этой вкладкой.
   * Отказ открывает окно «Обновления»: там причина, журнал и «Обновить установщиком». */
  async function reportHubUpdateOutcome() {
    let pending = null;
    try {
      pending = JSON.parse(sessionStorage.getItem(HUB_UPDATE_PENDING_KEY) || "null");
      sessionStorage.removeItem(HUB_UPDATE_PENDING_KEY);
    } catch (e) {
      pending = null;
    }
    if (!pending || !hubVersion) return;
    if (pending.from && isNewerVersion(hubVersion, pending.from)) {
      toast(`Диспетчер обновлён: ${pending.from} → ${hubVersion}`);
      return;
    }
    await refreshCompanionStatus({ quiet: true });
    const outcome = (hubBlock(lastCompanionStatus) || {}).self_update_outcome;
    toast(outcome && outcome.rc !== 0
      ? "Обновление диспетчера не удалось — причина в окне «Обновления»"
      : `Диспетчер перезапущен, но его версия прежняя (${hubVersion})`);
    openUpdatesDialog();
  }

  async function applyHubFlow(btn) {
    if (companionBusy) return;
    const errorEl = byId("updates-error");
    errorEl.textContent = "";
    const confirmed = await styledConfirm(
      "Обновить диспетчер",
      "Диспетчер перезапустится, стенды продолжат работать. Обновить?",
      "Обновить",
      "Диспетчер завершится и перезапустится новой версией; запущенные стенды продолжат работать."
    );
    if (!confirmed) return;
    companionBusy = true;
    setButtonBusy(btn, COMPANION_ACTION_BUSY.apply_hub);
    updateCompanionActions(null);
    let launched = null;
    let waitTimer = null;
    try {
      // Обрыв ожидания не отменяет запуск помощника на сервере, поэтому исход —
      // «не подтвердил» с «Проверить», а не отказ.
      const data = await Promise.race([
        apiSend("POST", COMPANION_ACTION_PATHS.apply_hub, {}),
        new Promise((resolve, reject) => {
          waitTimer = setTimeout(
            () => reject(new Error(`Нет ответа за ${HUB_APPLY_WAIT_MS / 1000} с`)),
            HUB_APPLY_WAIT_MS);
        }),
      ]);
      launched = (data && data.result) || {};
      if (launched.reason === "staging_in_progress") {
        toast("Скачивание уже идёт — дождитесь завершения и нажмите ещё раз");
      }
    } catch (e) {
      // сервер сразу вызывает request_self_shutdown, поэтому ответ
      // может оборваться — ошибку нельзя писать в errorEl уже закрытого окна.
      // Явный оверлей с кнопкой «Проверить» вместо молчаливой ошибки.
      // Отказ из-за прав -- не обрыв: диспетчер жив, причина остаётся в окне.
      if (e && e.data && e.data.kind === "elevation_required") {
        setNote(errorEl, describeApiError(e));
        requireUpdatesElevation();
      } else {
        closeUpdatesDialog();
        showInstallOverlay(
          "Диспетчер не подтвердил обновление — возможно, он уже перезапускается.",
          "Нажмите «Проверить».",
          true,
          "Проверить",
          () => recheckHubAndReload("Диспетчер не подтвердил обновление.", describeApiError(e)),
          `${describeApiError(e)}. Проверьте, открылся ли диспетчер заново, и обновите страницу.`
        );
        return;
      }
    } finally {
      clearTimeout(waitTimer);
      companionBusy = false;
      clearButtonBusy(btn);
      updateCompanionActions(lastCompanionStatus); // разблокировать остальные действия окна
    }
    if (launched && launched.launched) {
      closeUpdatesDialog();
      await waitForHubRestart(launched);
    }
    await refreshCompanionStatus({ quiet: true });
  }

  /** «Обновить установщиком» после неудачного самообновления: скачать (если ещё нет) и
   * сразу предложить установку — одной кнопкой, в любом виде окна. */
  async function repairHubByInstaller(btn) {
    const ready = () => pendingInstaller(lastCompanionStatus) || pendingHubInstaller(lastCompanionStatus);
    if (!ready()) await runCompanionAction("stage_installer", btn);
    // Скачивание идёт в фоне: ждём его, пока окно открыто, и сразу предлагаем установку.
    const downloading = () => ((lastCompanionStatus && lastCompanionStatus.staging) || {}).running;
    while (!ready() && downloading() && updatesDialogIsOpen()) {
      await new Promise((resolve) => setTimeout(resolve, 1000));
      await refreshCompanionStatus({ quiet: true });
    }
    if (ready()) {
      await installUpdateFlow(btn);
      return;
    }
    const staging = lastCompanionStatus && lastCompanionStatus.staging;
    if (staging && staging.running) {
      // Скачивание идёт в фоне после «Проверить»: это не «установщика в канале нет».
      toast("Скачивание уже идёт — дождитесь завершения и нажмите ещё раз");
      return;
    }
    const errorEl = byId("updates-error");
    if (errorEl && !errorEl.textContent) {
      errorEl.textContent = "Установщика с более новым диспетчером в канале обновлений нет. " +
        "Скачайте новую поставку у издателя BPMkit и запустите установку.";
    }
  }

  async function installUpdateFlow(btn) {
    if (companionBusy) return;
    const status = lastCompanionStatus;
    const staged = pendingInstaller(status) || pendingHubInstaller(status);
    const errorEl = byId("updates-error");
    errorEl.textContent = "";
    if (!staged) {
      errorEl.textContent = COMPANION_ACTION_REASONS.apply_installer;
      return;
    }
    // пауза раскатки — предупреждение до обычного подтверждения установки.
    if (!(await confirmPausedInstall(status, staged.version))) return;
    const confirmed = await styledConfirm(
      "Установить обновление",
      INSTALL_CLOSE_APPS_NOTE,
      "Установить",
      `${installerPreviewText(status, staged)} ${INSTALL_CLOSE_APPS_DETAILS}`
    );
    if (!confirmed) return;
    companionBusy = true;
    setButtonBusy(btn, COMPANION_ACTION_BUSY.apply_installer);
    updateCompanionActions(null);
    let launched = null;
    try {
      const data = await apiSend("POST", COMPANION_ACTION_PATHS.apply_installer,
        { version: staged.version });
      const result = (data && data.result) || {};
      if (result.reason === "staging_in_progress") {
        // Установщик не запускался: идёт скачивание — ждать перезапуска нечего.
        toast("Скачивание уже идёт — дождитесь завершения и нажмите ещё раз");
      } else {
        launched = result;
        rememberPendingInstall(status, staged);
      }
    } catch (e) {
      setNote(errorEl, describeApiError(e));
      // отказ из-за прав — плашка с кнопкой перезапуска нужна сразу, даже если
      // проба каталога установки прав не потребовала.
      if (e && e.data && e.data.kind === "elevation_required") requireUpdatesElevation();
    } finally {
      companionBusy = false;
      clearButtonBusy(btn);
    }
    if (launched) {
      closeUpdatesDialog();
      await waitForInstallerRestart(launched);
    }
    await refreshCompanionStatus({ quiet: true });
  }

  // --- уведомления браузера об обновлениях ---
  //
  // Разрешение браузера спрашивается ТОЛЬКО по действию человека — переключателем
  // «Настройки → Обновления»; сам выбор хранится в браузере (это удобство конкретного
  // зрителя, а не настройка диспетчера). Каждое событие показывается один раз:
  // «найдено обновление X» и «X скачано, готово к установке».

  const NOTIFY_PREF_KEY = "standkit-updates-notify";
  const NOTIFY_SEEN_KEY = "standkit-updates-notified";
  const NOTIFY_SEEN_LIMIT = 20;

  function notificationsSupported() {
    return typeof window.Notification === "function";
  }

  function notificationsWanted() {
    try {
      return localStorage.getItem(NOTIFY_PREF_KEY) === "1";
    } catch (e) {
      return false;
    }
  }

  function setNotificationsWanted(on) {
    try {
      localStorage.setItem(NOTIFY_PREF_KEY, on ? "1" : "0");
    } catch (e) {
      // Хранилище недоступно — переключатель просто не переживёт перезагрузку.
    }
  }

  function renderNotifyToggle(message) {
    const toggle = byId("updates-notify-toggle");
    const note = byId("updates-notify-note");
    if (!toggle) return;
    const supported = notificationsSupported();
    const permission = supported ? window.Notification.permission : "unsupported";
    toggle.disabled = !supported;
    toggle.checked = supported && permission === "granted" && notificationsWanted();
    let text = message || "";
    if (!text) {
      if (!supported) text = "Этот браузер не поддерживает уведомления — о новой версии скажут бейдж на кнопке «Обновления» и заголовок вкладки.";
      else if (permission === "denied") text = "Уведомления для этой страницы запрещены в настройках браузера — работают бейдж и заголовок вкладки.";
      else if (!toggle.checked) text = "Без уведомлений о новой версии скажут бейдж на кнопке «Обновления» и заголовок вкладки «(1) …».";
    }
    if (note) {
      note.textContent = text;
      note.hidden = !text;
    }
  }

  function setupUpdateNotifications() {
    const toggle = byId("updates-notify-toggle");
    if (!toggle) return;
    renderNotifyToggle();
    toggle.addEventListener("change", async () => {
      if (!toggle.checked) {
        setNotificationsWanted(false);
        renderNotifyToggle();
        return;
      }
      if (!notificationsSupported()) {
        renderNotifyToggle();
        return;
      }
      let permission = window.Notification.permission;
      if (permission === "default") {
        try {
          permission = await window.Notification.requestPermission();
        } catch (e) {
          permission = "denied";
        }
      }
      if (permission !== "granted") {
        setNotificationsWanted(false);
        renderNotifyToggle("Браузер не разрешил уведомления — о новой версии скажут бейдж и заголовок вкладки.");
        return;
      }
      setNotificationsWanted(true);
      renderNotifyToggle("Уведомления включены.");
      if (lastCompanionStatus) maybeNotifyUpdates(lastCompanionStatus);
    });
  }

  function notifiedKeys() {
    try {
      const raw = JSON.parse(localStorage.getItem(NOTIFY_SEEN_KEY) || "[]");
      return Array.isArray(raw) ? raw : [];
    } catch (e) {
      return [];
    }
  }

  function markNotified(key) {
    try {
      const keys = notifiedKeys().filter((k) => k !== key);
      keys.push(key);
      localStorage.setItem(NOTIFY_SEEN_KEY, JSON.stringify(keys.slice(-NOTIFY_SEEN_LIMIT)));
    } catch (e) {
      // см. setNotificationsWanted
    }
  }

  /** События уведомлений по снимку канала: найдено обновление / готово к установке. */
  function updateNotificationEvents(status) {
    const rel = releasesBlock(status);
    const current = rel.current_version || "";
    const latest = rel.known_latest || "";
    const events = [];
    // «найдено обновление» — только когда известная версия НОВЕЕ установленной.
    if (isNewerVersion(latest, current)) {
      events.push({
        key: `found:${latest}`,
        title: "BPMkit: найдено обновление",
        body: `Доступна версия ${latest} (установлена ${current}).`,
      });
    }
    const installer = pendingInstaller(status);
    const ready = installer ? installer.version : (rel.staged_version || "");
    if (ready && (!current || isNewerVersion(ready, current))) {
      events.push({
        key: `ready:${ready}`,
        title: "BPMkit: обновление готово к установке",
        body: `Версия ${ready} скачана и проверена. Откройте «Обновления» в диспетчере стендов.`,
      });
    }
    return events;
  }

  function maybeNotifyUpdates(status) {
    if (!notificationsSupported() || !notificationsWanted()) return;
    if (window.Notification.permission !== "granted") return;
    const seen = notifiedKeys();
    updateNotificationEvents(status).forEach((evt) => {
      if (seen.includes(evt.key)) return;
      markNotified(evt.key);
      try {
        const n = new window.Notification(evt.title, { body: evt.body, tag: `bpmkit-${evt.key}` });
        n.onclick = () => {
          window.focus();
          openUpdatesDialog();
          n.close();
        };
      } catch (e) {
        // Браузер отказал показать (например, политика) — остаются бейдж и заголовок.
      }
    });
  }

  function setDetail(id, text, title) {
    const node = byId(id);
    if (!node) return;
    node.textContent = text || "";
    node.title = (text && title) || "";
    node.hidden = !text;
  }

  // Пункт «Паттерны» — только справка: тела паттернов выдаются онлайн по
  // лицензии (MCP берёт раздел с сервера издателя), загружать на диск нечего,
  // поэтому кнопок загрузки здесь нет. Строку собирает канал
  // (`patterns.server.line`, см. standkit_companion.patterns.stats_line):
  // «N паттернов на сервере, библиотека обновлена ДД.ММ.ГГГГ, доступ по лицензии»,
  // «доступ по лицензии: лицензия не активна» или «нет связи с сервером».
  // Индекс паттернов канал докачивает сам (сверка отпечатка с сервером на тике и
  // по «Проверить обновления»); чип «актуален» — только при совпадении индексов
  // (`server.index.status === "ok"`, см. standkit_companion.patterns.reconcile_index).
  let patternsStatsLive = null;
  // Строка деталей пункта «Паттерны» собирается из двух причин: сверка индекса с
  // сервером и остановленный цикл канала.
  let patternsIndexDetail = "";
  let patternsCycleDetail = "";
  let patternsIndexHint = "";
  let patternsCycleHint = "";

  /** Более свежий из двух снимков счётчика (по `checked_at`, ISO-метки UTC одного вида). */
  function newerPatternsStats(a, b) {
    if (!a) return b || null;
    if (!b) return a;
    return String(b.checked_at || "") > String(a.checked_at || "") ? b : a;
  }

  /** Причина «не актуален» у сверки индекса паттернов — для строки деталей. */
  function patternsIndexReason(index) {
    const ix = index || {};
    if (ix.status === "stale") {
      return "Индекс паттернов устарел — нажмите «Проверить обновления».";
    }
    if (ix.status === "not_published") {
      return "Индекс паттернов на сервере ещё не опубликован издателем";
    }
    return "";
  }

  /** Чип пункта «Паттерны»: «актуален» — ТОЛЬКО когда индекс у клиента совпал с
   * индексом на сервере (`index.status === "ok"`); пока фоновая сверка идёт —
   * «обновляется…»; иначе причина (устарел / нет связи / лицензия / не опубликован). */
  function renderPatternsServer(server) {
    const metaEl = byId("upd-patterns-meta");
    if (!metaEl) return;
    const s = server || {};
    const ix = s.index || {};
    const line = s.line || "Паттерны: проверяем сервер…";
    // в узкой колонке строки — две строки; полная фраза подсказкой.
    metaEl.textContent = line.replace(/, доступ по лицензии$/, "");
    metaEl.title = line;
    if (ix.status === "ok") {
      setChip("upd-patterns-chip", "ok", "актуален", "");
    } else if (s.refreshing) {
      setChip("upd-patterns-chip", null, "обновляется…", "");
    } else if (ix.status === "stale") {
      setChip("upd-patterns-chip", "err", "устарел", ix.detail || "");
    } else if (ix.status === "no_license" || s.status === "no_license") {
      setChip("upd-patterns-chip", "err", "лицензия не активна", ix.detail || s.detail || "");
    } else if (ix.status === "offline" || s.status === "offline") {
      setChip("upd-patterns-chip", null, "нет связи", ix.detail || s.detail || "");
    } else if (ix.status === "not_published") {
      setChip("upd-patterns-chip", null, "не опубликован", ix.detail || "");
    } else {
      setChip("upd-patterns-chip", null, "", "");
    }
    patternsIndexDetail = patternsIndexReason(ix);
    patternsIndexHint = ix.status === "stale" ? String(ix.detail || "не совпадает с сервером") : "";
    renderPatternsDetail();
  }

  function renderPatternsDetail() {
    // Видна одна причина (плашка — две строки), остальное — в подсказке.
    const parts = [patternsIndexDetail, patternsCycleDetail].filter(Boolean);
    const hints = [patternsIndexHint, parts[1], patternsCycleHint].filter(Boolean);
    setDetail("upd-patterns-detail", parts[0] || "", hints.join(" · "));
  }

  function renderPatternsRow(status) {
    const block = patternsBlock(status);
    const cycle = ((status && status.cycles) || {}).patterns || {};
    // Индекс разделов (метаданные без тел) канал обновляет сам; если его цикл
    // остановлен — причина видна строкой деталей, справка о сервере остаётся.
    const failed = !!cycle.halted || block.status === "error";
    const reason = !failed ? "" : (cycle.halted
      ? (cycle.halt_reason || "повторы остановлены до вмешательства")
      : (String(block.detail || "") || "ошибка обновления индекса"));
    patternsCycleDetail = reason ? "Индекс разделов не обновлён — нажмите «Проверить обновления»." : "";
    patternsCycleHint = reason;
    renderPatternsServer(newerPatternsStats(patternsStatsLive, block.server || null));
  }

  /** Счётчик библиотеки на сервере и сверка индекса: ответ мгновенный, сеть (и
   * докачка индекса, до 15 с) — в фоне канала (`refreshing: true` — перечитываем
   * через полторы секунды, не больше 14 раз). */
  async function refreshPatternsStats(attempt) {
    const n = attempt || 0;
    let data = null;
    try {
      data = await apiGet("/api/companion/patterns-stats");
    } catch (e) {
      return; // свободная редакция (503) и сбои хаба — строку не трогаем
    }
    patternsStatsLive = newerPatternsStats(patternsStatsLive, data);
    if (data && !data.checked_at) patternsStatsLive = data;
    // «обновляется…» — по последнему ответу, даже если значение ещё прежнее.
    if (patternsStatsLive && data) {
      patternsStatsLive = Object.assign({}, patternsStatsLive, { refreshing: !!data.refreshing });
    }
    renderPatternsServer(patternsStatsLive);
    if (data && data.refreshing && n < 14) {
      setTimeout(() => refreshPatternsStats(n + 1), 1500);
    }
  }

  /** Байты → «12,3 МБ» для строки хода скачивания. */
  function formatMegabytes(bytes) {
    const n = Number(bytes) || 0;
    return `${(n / 1048576).toFixed(1).replace(".", ",")} МБ`;
  }

  /** что показывать в строке MCP окна «Обновления»: ОДНО состояние (`state`), одна фраза
   * (`detail`) и не больше одного действия. Состояния: `none`, `available` (версия
   * известна, файла нет), `downloading`, `staged_binary`, `staged_installer`,
   * `installer_running`, `error`.
   *
   * Видимость и доступность кнопок считаются по ОДНОМУ условию: «Установить» —
   * только при `actions.apply_update` (файл версии скачан и проверен), иначе она
   * висела выключенной без причины. Версия известна, но не скачана — «Скачать»
   * (`stage_update`) с причиной в строке деталей: идёт ли докачка (`resume_bytes`),
   * чем кончилась прошлая попытка (`status=error`, `detail`). «Откатить» рядом с
   * доступным обновлением не показывается. Чистая функция — без DOM. */
  function mcpUpdateView(status) {
    const rel = releasesBlock(status);
    const actions = (status && status.actions) || {};
    const hasNew = !!rel.update_available;
    const latest = rel.known_latest || "";
    const installer = pendingInstaller(status);
    const launched = installerBlock(status).launched;
    const staging = (status && status.staging) || {};
    const view = {
      state: "none",
      install: false,
      stage: false,
      installInstaller: false,
      stageInstaller: false,
      stageLabel: "Скачать",
      stageState: "",
      detail: "",
      hint: "",
      rollback: !!rel.rollback_available && !hasNew,
    };
    if (launched && launched.running) {
      view.state = "installer_running";
      view.detail = `Установщик ${launched.version || ""} выполняется — диспетчер перезапустится сам.`;
      return view;
    }
    // при готовом установщике (он обновляет всё сразу) кнопка тихой подмены не
    // показывается: в строке одна «Установить» — установщиком (клиент 08.12.2026).
    if (installer) {
      view.state = "staged_installer";
      view.installInstaller = true;
      view.detail = `Версия ${installer.version} скачана и проверена — нажмите «Установить».`;
      return view;
    }
    if (!hasNew) return view;
    if (!rel.requires_installer && rel.staged_version) {
      view.state = "staged_binary";
      view.install = actions.apply_update === true;
      view.detail = `Версия ${rel.staged_version} скачана и проверена` +
        (view.install ? " — нажмите «Установить»." : ".");
      return view;
    }
    if (staging.running && (staging.kind === "release" || staging.kind === "installer")) {
      view.state = "downloading";
      view.detail = `Версия ${latest || staging.version || ""} скачивается.`;
      return view;
    }
    if (rel.requires_installer) {
      view.state = "available";
      view.stageInstaller = true;
      view.detail = `Версия ${latest} ставится установщиком — нажмите «Скачать установщик».`;
      return view;
    }
    view.stage = true;
    const done = Number(rel.resume_bytes) || 0;
    const total = Number(rel.resume_size_bytes) || 0;
    const progress = done > 0
      ? `скачано ${formatMegabytes(done)}${total > done ? ` из ${formatMegabytes(total)}` : ""}, докачка продолжится с места`
      : "";
    if (rel.status === "error") {
      view.state = "error";
      view.stageState = "error";
      view.stageLabel = "Повторить";
      const reason = String(rel.detail || "").trim() || "причина не сообщена";
      view.detail = `Версия ${latest} не скачана — нажмите «Повторить».`;
      view.hint = reason + (progress ? ` (${progress})` : "");
    } else if (done > 0) {
      view.state = "available";
      view.stageState = "partial";
      view.stageLabel = "Докачать";
      view.detail = `Версия ${latest}: скачано ${formatMegabytes(done)}` +
        `${total > done ? ` из ${formatMegabytes(total)}` : ""} — нажмите «Докачать».`;
      view.hint = "Докачка продолжится с места остановки.";
    } else {
      view.state = "available";
      view.stageState = "pending";
      view.detail = `Версия ${latest} ещё не скачана — нажмите «Скачать».`;
      view.hint = "Установка станет доступна после проверки файла.";
    }
    return view;
  }

  // --- где работает MCP: чип шапки, строка окна «Обновления», раздел «MCP-сервер» ---

  function pluralRu(n, one, few, many) {
    const d = n % 10;
    const h = n % 100;
    if (d === 1 && h !== 11) return one;
    if (d >= 2 && d <= 4 && (h < 12 || h > 14)) return few;
    return many;
  }

  /** «в 1 хосте», «в 3 хостах». */
  function inHosts(n) {
    return n % 10 === 1 && n % 100 !== 11 ? `в ${n} хосте` : `в ${n} хостах`;
  }

  /** Процессы старой версии одной записью на хост: «1.5.162 (2 процесса)». */
  function staleHosts(stale) {
    const rows = [];
    (stale || []).forEach((item) => {
      const row = rows.find((r) => r.host === item.host && r.version === item.version);
      if (row) row.count += 1;
      else rows.push({ host: item.host, version: item.version, count: 1 });
    });
    return rows.map((r) => Object.assign(r, { text: r.version +
      (r.count > 1 ? ` (${r.count} ${pluralRu(r.count, "процесс", "процесса", "процессов")})` : "") }));
  }

  /** Состояние MCP из блока releases статуса канала (поле mcp_runtime). */
  function mcpRuntimeView(rel) {
    const rt = rel && rel.mcp_runtime;
    if (!rt) return { state: null, line: "", staleText: "" };
    const hosts = (rt.hosts || []).join(", ");
    const installed = rel.current_version || "";
    if (rt.state === "not_running") {
      return {
        state: "not_running",
        line: "Не запущен: MCP запустится, когда вы откроете ИИ-хост с BPMkit, перезапуск не нужен.",
        staleText: "",
      };
    }
    if (rt.state === "stale") {
      const staleText = staleHosts(rt.stale)
        .map((item) => `${item.host}: работает ${item.text}`)
        .join("; ");
      return {
        state: "stale",
        line: `${staleText}${installed ? `, установлена ${installed}` : ""} — перезапустите хост`,
        staleText,
      };
    }
    const version = rt.running_version || installed;
    return {
      state: "running",
      line: `Актуально: работает ${version} ${hosts ? "в " + hosts : inHosts(rt.count || 0)}.`,
      staleText: "",
    };
  }

  // Свежесть двух источников о процессах MCP: номер момента, когда каждый СПРОШЕН.
  // Статус канала опрашивается раз в 5 минут, поэтому он не главнее более позднего overview.
  let mcpDataSeq = 0;
  let companionStatusSeq = 0;
  let mcpOverviewSeq = 0;

  /** Сводка mcp_runtime по процессам из overview (то же, что runtime_summary на сервере). */
  function mcpRuntimeFromProcesses(processes, installed) {
    const hosts = [];
    const stale = [];
    processes.forEach((p) => {
      const label = p.host_label || "неизвестный хост";
      if (hosts.indexOf(label) < 0) hosts.push(label);
      if (installed && p.version && compareVersions(installed, p.version) > 0) {
        stale.push({ host: label, version: p.version, pid: p.pid });
      }
    });
    let state = "running";
    if (!processes.length) state = "not_running";
    else if (stale.length) state = "stale";
    let running = null;
    if (stale.length) running = stale[0].version;
    else if (processes.length) running = processes[0].version;
    return { state, count: processes.length, hosts, stale, running_version: running, processes };
  }

  /** Где работает MCP по самому свежему источнику; null -- не знает ни один. */
  function currentMcpRuntime(rel, installed) {
    const polled = rel.mcp_runtime || null;
    const ov = lastMcpOverview;
    if (ov && ov.processes_known && (!polled || mcpOverviewSeq > companionStatusSeq)) {
      return mcpRuntimeFromProcesses(ov.processes || [], installed);
    }
    return polled;
  }

  /** Сводка для чипа и раздела: свежие процессы плюс установленная версия. */
  function mcpChipModel() {
    const rel = releasesBlock(lastCompanionStatus);
    const lic = lastLicense || {};
    const installed = String(rel.current_version || lic.mcp_version || "").trim();
    const rt = currentMcpRuntime(rel, installed);
    if (!rt) return null;
    return { rt, installed };
  }

  function renderMcpChip() {
    const chip = byId("mcp-chip");
    if (!chip) return;
    const model = mcpChipModel();
    if (!model) {
      chip.hidden = true;
      return;
    }
    const { rt, installed } = model;
    let text;
    let cls;
    let title;
    if (rt.state === "stale") {
      const first = (rt.stale || [])[0] || {};
      text = `MCP ${first.version || rt.running_version || ""} · работает старая`;
      cls = "is-stale";
      title = `${mcpRuntimeView({ mcp_runtime: rt, current_version: installed }).line}. ` +
        "Нажмите, чтобы открыть раздел «MCP-сервер».";
    } else if (rt.state === "running") {
      text = `MCP ${rt.running_version || installed} · работает ${inHosts(rt.count || 0)}`;
      cls = "is-running";
      title = `MCP работает: ${(rt.hosts || []).join(", ") || inHosts(rt.count || 0)}. Нажмите, чтобы открыть раздел «MCP-сервер».`;
    } else {
      text = `MCP ${installed} · не запущен`.replace("MCP  ·", "MCP ·");
      cls = "is-not-running";
      title = "MCP не запущен: он запустится, когда вы откроете ИИ-хост с BPMkit. Перезапуск не нужен.";
    }
    chip.hidden = false;
    chip.className = `mcp-chip ${cls}`;
    chip.title = title;
    byId("mcp-chip-text").textContent = text;
  }

  let lastMcpOverview = null;
  let mcpOverviewBusy = false;
  let mcpOtherHostsOpen = false;

  async function refreshMcpOverview(force) {
    if (mcpOverviewBusy) return;
    mcpOverviewBusy = true;
    const asked = ++mcpDataSeq;
    const err = byId("mcp-hosts-error");
    try {
      const data = await apiGet(`/api/mcp/overview${force ? "?force=1" : ""}`);
      lastMcpOverview = data;
      mcpOverviewSeq = asked;
      if (err) err.textContent = (data.hosts && !data.hosts.ok && data.hosts.error) || "";
    } catch (e) {
      if (err) err.textContent = describeApiError(e);
    } finally {
      mcpOverviewBusy = false;
    }
    renderMcpPane();
    renderMcpChip();
  }

  function setMcpCard(id, value, cls, sub) {
    const el = byId(id);
    if (el) {
      el.textContent = value;
      el.className = "mcp-card-v" + (cls ? ` ${cls}` : "");
    }
    const subEl = byId(`${id}-sub`);
    if (subEl) subEl.textContent = sub || "";
  }

  function renderMcpPane() {
    const rel = releasesBlock(lastCompanionStatus);
    const lic = lastLicense || {};
    const installed = String(rel.current_version || lic.mcp_version || "").trim();
    setMcpCard("mcp-installed", installed || "неизвестна", installed ? "" : "is-muted",
      installed ? "" : "укажите CLI BPMkit в разделе «Основные»");

    const rt = currentMcpRuntime(rel, installed);
    const procs = rt ? rt.processes || [] : (lastMcpOverview || {}).processes || [];
    if (!rt) {
      setMcpCard("mcp-running", "нет данных", "is-muted", "процессы MCP видны с каналом обновлений");
    } else if (!procs.length) {
      setMcpCard("mcp-running", "не запущен", "is-muted",
        "запустится, когда вы откроете ИИ-хост с BPMkit");
    } else {
      const earliest = procs.map((p) => p.started_at).filter(Boolean).sort()[0];
      const stale = rt && rt.state === "stale";
      setMcpCard("mcp-running", (rt && rt.running_version) || procs[0].version,
        stale ? "is-warn" : "is-ok",
        `${procs.length} ${pluralRu(procs.length, "процесс", "процесса", "процессов")}` +
          (earliest ? `, с ${new Date(earliest).toLocaleString("ru-RU")}` : ""));
    }
    const licLabel = lic.status ? (LICENSE_STATE_LABELS[lic.status] || [lic.status])[0] : "";
    const licOk = LICENSE_CHANNEL_STATUSES.indexOf(lic.status) >= 0;
    const licUnknown = licensePending() ? "проверяется…" : licenseUnknownText() && "не удалось проверить";
    setMcpCard("mcp-license", licUnknown || licLabel || "нет лицензии", licOk ? "is-ok" : "is-muted",
      [lic.tier_label || lic.tier, lic.licensee].filter(Boolean).join(", "));

    const note = byId("mcp-state-note");
    const view = mcpRuntimeView({ mcp_runtime: rt, current_version: installed });
    if (note) {
      note.hidden = !view.line;
      byId("mcp-state-text").textContent = view.line;
      // «Перезапустить MCP» рядом с фразой нужна, только когда работает старая версия
      byId("mcp-note-restart-btn").hidden = view.state !== "stale";
      note.className = "mcp-state-note" + (view.state === "stale" ? " is-stale" : "");
    }
    renderMcpHosts(procs, installed);
  }

  function hostNowCell(procs, installed, row) {
    // стенды ведёт сервер по сети: локального процесса у такого хоста нет
    if (!procs.length && row && row.transport === "remote" && row.server) {
      return row.server.ok
        ? `<span class="mcp-now-run">сервер ${escapeHtml(row.server.version || "отвечает, версия неизвестна")}</span>`
        : '<span class="mcp-now-stale">сервер не отвечает</span>';
    }
    if (!procs.length) return '<span class="mcp-no">не запущен</span>';
    const byVersion = {};
    procs.forEach((p) => { (byVersion[p.version] = byVersion[p.version] || []).push(p); });
    return Object.keys(byVersion).map((version) => {
      const list = byVersion[version];
      const stale = installed && compareVersions(installed, version) > 0;
      const cls = stale ? "mcp-now-stale" : "mcp-now-run";
      const tip = list.map((p) => `pid ${p.pid}` +
        (p.started_at ? `, с ${new Date(p.started_at).toLocaleString("ru-RU")}` : "")).join("; ");
      const marks = [list.length > 1 ? `${list.length} ${pluralRu(list.length, "процесс", "процесса", "процессов")}` : "",
        stale ? "старая" : ""].filter(Boolean).join(", ");
      return `<span class="${cls}" title="${escapeAttr(tip)}">работает ${escapeHtml(version)}${marks ? ` (${marks})` : ""}</span>`;
    }).join("<br>");
  }

  function hostConnectedCell(row) {
    if (row.registered === true) {
      if (row.transport === "remote") {
        let port = "";
        let url = null;
        try {
          url = new URL(row.url);
          port = url.port;
        } catch (e) {
          port = "";
        }
        if (url && /\/dev\/mcp\/?$/.test(url.pathname)) {
          return `<span class="mcp-yes" title="${escapeAttr(row.url)}">да, BPMkit Server ${escapeHtml(url.host)}</span>`;
        }
        return `<span class="mcp-yes" title="${escapeAttr(row.url || "")}">да, по сети${port ? " :" + escapeHtml(port) : ""}</span>`;
      }
      return '<span class="mcp-yes">да, stdio</span>';
    }
    if (row.registered === false) return '<span class="mcp-no">нет</span>';
    const why = row.ui_only ? "настройка в приложении" : "конфиг не найден";
    return `<span class="mcp-no" title="${escapeAttr(row.note || "")}">неизвестно<span class="mcp-host-hint">${escapeHtml(why)}</span></span>`;
  }

  /** Короткое имя хоста и куда вставлять его блок: формат конфига по id хоста мастера. */
  function hostBlockTarget(h) {
    const short = String(h.label || h.id || "хост").split(/ \/ | \(/)[0].trim();
    const path = h.config || "";
    const file = path ? path : "файл конфига хоста (путь на этой машине не найден)";
    if (h.id === "codex") {
      return { short, what: "таблица [mcp_servers.BPMkit] (TOML)",
        where: `${file}, отдельной таблицей [mcp_servers.BPMkit] в конец файла` };
    }
    if (h.id === "dsh") {
      return { short, what: "элемент insert патча профиля (YAML)",
        where: `${file}, в список элементов патча профиля` };
    }
    if (h.id === "vscode") {
      return { short, what: "запись BPMkit для раздела servers (JSON)",
        where: "файл, который открывает команда VS Code «MCP: Open User Configuration», в раздел servers" };
    }
    return { short, what: "запись BPMkit для раздела mcpServers (JSON)",
      where: `${file}, в раздел mcpServers` };
  }

  function renderMcpHosts(procs, installed) {
    const tbody = byId("mcp-hosts-tbody");
    if (!tbody) return;
    const hosts = ((lastMcpOverview || {}).hosts || {}).clients || [];
    const byHost = {};
    const unmatched = [];
    procs.forEach((p) => {
      if (p.host_id) (byHost[p.host_id] = byHost[p.host_id] || []).push(p);
      else unmatched.push(p);
    });
    const inUse = (h) => h.found || h.registered === true || byHost[h.id];
    const rowHtml = (h) => {
      const target = hostBlockTarget(h);
      const tip = `Блок BPMkit для ${target.short}: ${target.what}, с путём к BPMkit.exe. ` +
        `Куда вставить: ${target.where}` +
        (h.registered === true
          ? `. ${target.short} уже подключён: блок нужен для переноса на другую машину или восстановления записи.`
          : ".");
      const copy = h.snippet_stdio
        ? `<button type="button" class="secondary small" data-mcp-copy="${escapeAttr(h.id)}" title="${escapeAttr(tip)}">Блок для ${escapeHtml(target.short)}</button>`
        : "";
      return `<tr><td>${escapeHtml(h.label)}${h.found ? "" : '<span class="mcp-host-hint">не найден на машине</span>'}</td>` +
        `<td>${hostConnectedCell(h)}</td><td>${hostNowCell(byHost[h.id] || [], installed, h)}</td>` +
        `<td class="mcp-host-copy">${copy}</td></tr>`;
    };
    let html = hosts.filter(inUse).map(rowHtml).join("");
    unmatched.forEach((p) => {
      html += `<tr><td>${escapeHtml(p.host_label || "неизвестный хост")}</td><td><span class="mcp-no">неизвестно</span></td>` +
        `<td>${hostNowCell([p], installed)}</td><td></td></tr>`;
    });
    const others = hosts.filter((h) => !inUse(h));
    if (others.length) {
      html += `<tr><td colspan="4"><button type="button" class="link-btn" id="mcp-hosts-other-btn" aria-expanded="${mcpOtherHostsOpen}">${mcpOtherHostsOpen ? "▾" : "▸"} Другие хосты (${others.length})</button></td></tr>`;
      if (mcpOtherHostsOpen) html += others.map(rowHtml).join("");
    }
    if (!html) {
      html = `<tr><td colspan="4" class="muted">${lastMcpOverview ? "Хосты не найдены." : "Загрузка…"}</td></tr>`;
    }
    tbody.innerHTML = html;
    const other = byId("mcp-hosts-other-btn");
    if (other) other.addEventListener("click", () => { mcpOtherHostsOpen = !mcpOtherHostsOpen; renderMcpPane(); });
    tbody.querySelectorAll("button[data-mcp-copy]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const host = hosts.find((h) => h.id === btn.dataset.mcpCopy);
        if (!host) return;
        const target = hostBlockTarget(host);
        copyText(host.snippet_stdio, `Скопировано: блок BPMkit для ${target.short}. ` +
          `Вставьте в ${target.where}, и перезапустите ${target.short}.`);
      });
    });
  }

  /** Открытие раздела и «Обновить»: процессы спрашиваются заново обоими путями. Статус
   *  канала отвечает быстро, overview ждёт список хостов от CLI. */
  function refreshMcpSection(force) {
    refreshCompanionStatus({ quiet: true });
    refreshMcpOverview(force);
  }

  function setupMcpPane() {
    const refresh = byId("mcp-hosts-refresh-btn");
    if (refresh) refresh.addEventListener("click", () => refreshMcpSection(true));
    const noteRestart = byId("mcp-note-restart-btn");
    if (noteRestart) noteRestart.addEventListener("click", () => byId("mcp-restart-btn").click());
    const restart = byId("mcp-restart-btn");
    if (restart) restart.addEventListener("click", async () => {
      const msg = byId("mcp-action-msg");
      setButtonBusy(restart, "Перезапуск");
      try {
        const data = await apiSend("POST", "/api/mcp/restart");
        if (msg) msg.textContent = data.message || "";
      } catch (e) {
        if (msg) msg.textContent = (e.data && e.data.message) || describeApiError(e);
      } finally {
        clearButtonBusy(restart);
      }
      // оба запроса сразу: overview ждёт CLI, а завершённый процесс не должен висеть
      refreshMcpSection(false);
    });
    // Один фрагмент для подключения по сети (родной http: Claude Code, Cursor, VS Code и
    // другие хосты, умеющие URL); токен -- заглушкой, его копирует отдельная кнопка.
    const netSnippet = byId("mcp-copy-net-snippet-btn");
    if (netSnippet) netSnippet.addEventListener("click", () => {
      const url = ((lastMcpOverview || {}).remote || {}).url ||
        (byId("mcpremote-url") || {}).textContent || "";
      copyText(JSON.stringify({ mcpServers: { BPMkit: {
        type: "http", url: url.trim(), headers: { Authorization: "Bearer <токен>" } } } }, null, 2),
        "Скопирован блок BPMkit для подключения по сети (запись для раздела mcpServers). Токен в " +
        "блоке заменён на <токен>: вставьте блок в раздел mcpServers конфига ИИ-хоста и замените " +
        "<токен> значением кнопки «Скопировать токен».");
    });
    const netToken = byId("mcp-copy-net-token-btn");
    if (netToken) netToken.addEventListener("click", () => copyNetToken());
    const token = byId("mcp-copy-token-btn");
    if (token) token.addEventListener("click", () => copyNetToken());
  }

  async function copyNetToken() {
    const msg = byId("mcp-action-msg");
    try {
      const data = await apiSend("POST", "/api/remote/token/reveal");
      await copyText(data.token || "", "Скопирован токен подключения по сети. Вставьте его вместо " +
        "<токен> в блоке BPMkit конфига ИИ-хоста. Не пересылайте токен в открытых каналах.");
    } catch (e) {
      if (msg) msg.textContent = describeApiError(e);
      toast(describeApiError(e));
    }
  }

  function renderMcpRow(status) {
    const rel = releasesBlock(status);
    const current = rel.current_version || "";
    const latest = rel.known_latest || "";
    const staged = rel.staged_version || "";
    // `update_available` — поле канала (стейджинг ИЛИ известная более новая
    // версия), а не пересчёт на глаз по `known_latest` vs `current_version` (та
    // сверка ломается на приближённом `current_version` из `running_version`).
    const hasNew = !!rel.update_available;
    // издатель объявил, что версия `latest` ставится установщиком — канал её
    // никогда не подготовит (`staged` для неё не появится, см.
    // `standkit_companion.releases.stage`), поэтому смотрим на флаг, а не на `staged`.
    const installerRequired = hasNew && !!rel.requires_installer;

    const currentEl = byId("upd-mcp-current");
    if (currentEl) {
      currentEl.textContent = current || "версия неизвестна";
      //: если версия — приближение (маркер работающего процесса, а не
      // честный `current.json`), title честно об этом говорит, не разбавляя строку.
      currentEl.title = rel.current_version_source === "running"
        ? "Приближённо: версия запущенного процесса (файл маркера установки не найден)"
        : (rel.current_version_source === "manifest"
          ? "Версия установленной поставки (manifest.json)"
          : "");
    }
    // что делать со строкой (скачать / установить / откатить) — одна
    // чистая функция `mcpUpdateView`, её же проверяет тест в node.
    const view = mcpUpdateView(status);
    if (installerRequired) {
      // чип как у соседних строк; про установщик говорят кнопка и серая подпись.
      setChip("upd-mcp-chip", "new", `доступна ${latest}`, "Обновление — установщиком BPMkit");
    } else if (staged) {
      setChip("upd-mcp-chip", "new", `доступна ${staged}`, "");
    } else if (view.stageState === "error") {
      setChip("upd-mcp-chip", "err", "не скачана", view.hint || view.detail);
    } else if (hasNew) {
      setChip("upd-mcp-chip", "new", `доступна ${latest}`, "");
    } else if (rel.status === "error") {
      setChip("upd-mcp-chip", "err", "ошибка", String(rel.detail || "ошибка проверки"));
    } else if (current) {
      setChip("upd-mcp-chip", "ok", "актуально", "");
    } else {
      setChip("upd-mcp-chip", null, "", "");
    }

    const checkFailed = "Проверка не удалась — нажмите «Проверить обновления».";
    setDetail("upd-mcp-detail",
      view.detail || (rel.status === "error" && rel.detail ? checkFailed : ""),
      view.state === "staged_installer"
        ? "Обновит MCP-сервер, диспетчер, скиллы и документацию. " +
          `${INSTALL_CLOSE_APPS_NOTE} ${INSTALL_CLOSE_APPS_DETAILS}`
        : view.detail ? view.hint : String(rel.detail || ""));
    // красным -- только отказ; «скачивается» и «скачана и проверена» -- обычный текст
    byId("upd-mcp-detail").className = view.detail && view.state !== "error" ? "upd-meta" : "upd-detail";

    // Вторая строка — «▸ Что нового в X · после установки перезапустите Claude
    // Desktop» — только при доступной версии (макет владельца): длинные абзацы
    // «скачивается заранее»/«установщик подмену не сделает» ушли из UI, их смысл
    // остаётся в title чипа/детали и в самом факте наличия кнопок.
    const sub = byId("upd-mcp-sub");
    if (sub) sub.hidden = view.state !== "staged_binary";
    const restartHint = byId("upd-mcp-restart-hint");
    if (restartHint) restartHint.hidden = view.state !== "staged_binary";
    const installerHint = byId("upd-mcp-installer-hint");
    if (installerHint) installerHint.hidden = !installerRequired || !!view.detail;

    const install = byId("upd-install-btn");
    // Пока кнопка занята, её подпись держит setButtonBusy — перерисовка статуса
    // не имеет права затереть спиннер (иначе он исчезает на середине действия).
    if (!companionBusy && install.dataset.idleLabel === undefined) {
      install.textContent = "Установить →";
    }
    // «Установить» видна, только когда её можно нажать (файл версии
    // скачан и проверен — `actions.apply_update`). Версия известна, но не скачана —
    // вместо выключенной «Установить» кнопка «Скачать» (ход — на ней же, отказ —
    // чипом «не скачана» и причиной в строке деталей).
    install.hidden = !view.install;
    const stageBtn = byId("upd-stage-btn");
    if (stageBtn) {
      stageBtn.hidden = !view.stage;
      if (!companionBusy && stageBtn.dataset.idleLabel === undefined) {
        stageBtn.textContent = view.stageLabel;
      }
    }

    // «Откатить» — только когда откат реально возможен И рядом нет доступного
    // обновления (откат рядом с новой версией только путал).
    byId("upd-rollback-btn").hidden = !view.rollback;

    // Где работает MCP: живые процессы по маркерам (mcp_runtime). Плашка «перезапустите»
    // -- только при живом процессе старой версии; MCP не запущен -- перезапуск не нужен.
    const view2 = mcpRuntimeView(rel);
    const runtimeEl = byId("upd-mcp-runtime");
    if (runtimeEl) {
      // старая версия -- плашка ниже говорит то же самое, строку не дублируем.
      runtimeEl.hidden = !view2.line || view2.state === "stale";
      // колонка строки узкая: длинное — коротко, полная фраза в подсказке.
      const shortLine = view2.state === "not_running"
        ? "Не запущен: запустится вместе с ИИ-хостом, перезапуск не нужен."
        : `${view2.line.split(" в ")[0]}.`;
      runtimeEl.textContent = view2.line.length > 70 ? shortLine : view2.line;
      runtimeEl.title = view2.line.length > 70 ? view2.line : "";
    }
    if (view2.state === "stale" && !hasNew && rel.status !== "error") {
      setChip("upd-mcp-chip", null, "работает старая", view2.staleText);
    }
    const note = byId("upd-restart-note");
    note.hidden = !rel.restart_required;
    if (rel.restart_required) {
      byId("upd-restart-title").textContent = "MCP устарел";
      const restartDetail = byId("upd-restart-detail");
      restartDetail.textContent = ": перезапустите ИИ-хост.";
      restartDetail.title = (view2.state === "stale" ? `${view2.staleText}. ` : "") +
        "Перезапустите хост, где работает MCP, или нажмите «Перезапустить MCP» на странице «MCP-сервер».";
    }
    renderMcpChip();

    renderInstallerRow(status);
    renderWhatsNew(status);

    // Фактическая версия MCP — единая функция-источник правды (см.
    // renderMcpVersion): current из канала — один из двух источников, вызов
    // после его обновления актуализирует и «О программе», и статус-строку.
    renderMcpVersion();
  }

  /** Свёрнутый по умолчанию спойлер «Что нового в X.Y.Z» в карточке MCP-сервера
   *. Раскрытие — нативным `<details>`, состояние раскрытия не обязано
   * переживать перезагрузку страницы и здесь не сохраняется. */
  function renderWhatsNew(status) {
    const rel = releasesBlock(status);

    const staged = rel.staged_version || "";
    const current = rel.current_version || "";
    const latest = rel.known_latest || "";
    // только посегментное «больше», не строковое неравенство.
    const hasNew = isNewerVersion(latest, current);
    // версия с установщиком никогда не станет `staged` (канал её не готовит —
    // см. `renderMcpRow`), но нотсы про НЕЁ пользователю нужны ровно тогда, когда он
    // видит «ставится установщиком»: это ответ на «ради чего идти за установщиком».
    const installerRequired = hasNew && !!rel.requires_installer;
    const targetVersion = installerRequired ? latest : (staged || current);
    const notesVersion = rel.release_notes_version || "";
    const notes = Array.isArray(rel.release_notes) ? rel.release_notes : [];
    const issues = Array.isArray(rel.known_issues) ? rel.known_issues : [];

    // Нотсы — ТОЛЬКО когда они точно про целевую версию (staged/установщик, если есть,
    // иначе установленную): бэкенд всегда отдаёт `release_notes` про свою «latest», и
    // если она разошлась с тем, что видит канал доставки, показать её текст значило бы
    // выдумать состав чужой версии.
    // 02.10.2026 (владелец): заметки показываются ВСЕГДА, когда бэкенд их отдал, —
    // с номером их версии в заголовке («Что нового в X»). Раньше показ требовал
    // совпадения с установленной/подготовленной версией и на хосте новее
    // опубликованной (или старее без подготовленной) кнопки не было вовсе.
    const showNotes = !!notesVersion && notes.length > 0;
    // Известные проблемы сервер уже отфильтровал по УСТАНОВЛЕННОЙ версии (`current` в
    // запросе) — показываем их независимо от совпадения с `notesVersion`.
    const showIssues = issues.length > 0;

    lastWhatsNew = (showNotes || showIssues)
      ? {
          version: showNotes ? notesVersion : (targetVersion || notesVersion),
          notes: showNotes ? notes.map(String) : [],
          issues: showIssues ? issues.map(String) : [],
        }
      : null;
    syncWhatsNewButtons();
  }

  // Правка владельца 02.10.2026: «Что нового» — кнопка у версии MCP (окно
  // «Обновления» и «О программе») и одна модалка. Release-notes есть только в
  // редакции с лицензией (их отдаёт бэкенд через канал); в свободной кнопок нет.
  // var, не let: syncWhatsNewButtons зовётся из renderMcpVersion, который может
  // сработать раньше, чем исполнение дойдёт до этой строки (TDZ).
  var lastWhatsNew = null;

  function syncWhatsNewButtons() {
    const paid = !!companionAvailable && licenseChannelOk();
    const show = paid && !!lastWhatsNew;
    ["upd-whatsnew-btn", "about-whatsnew-btn"].forEach((id) => {
      const btn = byId(id);
      if (!btn) return;
      btn.hidden = !show;
      if (show && lastWhatsNew.version) btn.title = `Что нового в ${lastWhatsNew.version}`;
    });
  }

  // Правка владельца 02.10.2026: категории заметок — по задачам пользователя, в
  // фиксированном порядке; «Главное» первым. Пункты приходят строками
  // «**Категория.** текст», важные — первыми; окно показывает первые WHATSNEW_VISIBLE пунктов категории,
  // остальное — по клику «и ещё N». Неизвестная категория встаёт перед «Другое».
  const WHATSNEW_ORDER = [
    "Главное",
    "Обновления от BPMSoft",
    "Удалённые стенды и BPMSoft 2.0",
    "BPMkit Server",
    "Ассистент для пользователей",
    "Данные и пакеты",
    "Страницы и схемы",
    "Документы",
    "Надёжность и исправления",
    "Другое",
  ];
  const WHATSNEW_VISIBLE = 5;
  // Правка владельца 13.10.2026: строка «**О релизе.** абзац» — вводный абзац над категориями (что за релиз,
  // для кого, зачем ставить), не группа; старый диспетчер показал бы её группой.
  const WHATSNEW_LEAD = "О релизе";

  /** Вводный абзац «О релизе» из строк клиентского блока (пусто — его нет). */
  function releaseNotesLead(lines) {
    const out = [];
    lines.forEach((raw) => {
      const line = String(raw).replace(/^\s*[-*]\s+/, "").trim();
      const m = line.match(/^\*\*(.+?)\*\*\s*(.*)$/);
      if (m && m[1].replace(/[.:]\s*$/, "").trim() === WHATSNEW_LEAD && m[2].trim()) {
        out.push(m[2].replace(/\*\*/g, "").trim());
      }
    });
    return out.join(" ");
  }

  /** Строки клиентского блока приходят как «**Категория.** текст» — группируем по
   * категории, разметку `**` не показываем. Строки без префикса — в «Другое»;
   * «О релизе» (13.10.2026) — не группа, см. releaseNotesLead. */
  function groupReleaseNotes(lines) {
    const byName = {};
    const seen = [];
    lines.forEach((raw) => {
      let line = String(raw).replace(/^\s*[-*]\s+/, "").trim();
      if (!line) return;
      let name = "";
      const m = line.match(/^\*\*(.+?)\*\*\s*(.*)$/);
      if (m) {
        name = m[1].replace(/[.:]\s*$/, "").trim();
        line = m[2].trim();
      }
      if (name === WHATSNEW_LEAD) return;
      line = line.replace(/\*\*/g, "");
      // Заглавной делаем только кириллицу: «doc-creator», «fs_probe» — имена, их не трогаем.
      if (/^[а-яё]/.test(line)) line = line.charAt(0).toUpperCase() + line.slice(1);
      const key = name || "Другое";
      if (!byName[key]) {
        byName[key] = { name: key, items: [] };
        seen.push(key);
      }
      byName[key].items.push(line);
    });
    const rank = (name) => {
      const i = WHATSNEW_ORDER.indexOf(name);
      if (i >= 0) return i;
      return WHATSNEW_ORDER.length - 1.5; // перед «Другое»
    };
    return seen
      .map((k, i) => ({ g: byName[k], i }))
      .sort((x, y) => rank(x.g.name) - rank(y.g.name) || x.i - y.i)
      .map((x) => x.g);
  }

  function openWhatsNew() {
    const data = lastWhatsNew;
    const overlay = byId("whatsnew-overlay");
    if (!data || !overlay) return;
    const title = byId("whatsnew-title");
    if (title) title.textContent = data.version ? `Что нового в ${data.version}` : "Что нового";
    const notesEl = byId("whatsnew-notes");
    if (notesEl) {
      notesEl.innerHTML = "";
      const lead = releaseNotesLead(data.notes);
      if (lead) {
        const p = document.createElement("p");
        p.className = "whatsnew-lead";
        p.textContent = lead;
        notesEl.appendChild(p);
      }
      groupReleaseNotes(data.notes).forEach((g) => {
        const wrap = document.createElement("div");
        wrap.className = "whatsnew-group" + (g.name === "Главное" ? " whatsnew-group-main" : "");
        const h = document.createElement("div");
        h.className = "whatsnew-group-title";
        h.textContent = g.name;
        const ul = document.createElement("ul");
        const extra = [];
        g.items.forEach((text, idx) => {
          const li = document.createElement("li");
          li.textContent = text;
          if (idx >= WHATSNEW_VISIBLE) {
            li.hidden = true;
            extra.push(li);
          }
          ul.appendChild(li);
        });
        wrap.appendChild(h);
        wrap.appendChild(ul);
        if (extra.length) {
          const more = document.createElement("button");
          more.type = "button";
          more.className = "link-btn whatsnew-more";
          more.textContent = `и ещё ${extra.length}`;
          more.addEventListener("click", () => {
            extra.forEach((li) => { li.hidden = false; });
            more.remove();
          });
          wrap.appendChild(more);
        }
        notesEl.appendChild(wrap);
      });
    }
    const issuesBox = byId("whatsnew-issues");
    const issuesEl = byId("whatsnew-issues-list");
    if (issuesEl) {
      issuesEl.innerHTML = "";
      data.issues.forEach((text) => {
        const li = document.createElement("li");
        li.textContent = text;
        issuesEl.appendChild(li);
      });
    }
    if (issuesBox) issuesBox.hidden = data.issues.length === 0;
    overlay.hidden = false;
  }

  function closeWhatsNew() {
    const overlay = byId("whatsnew-overlay");
    if (overlay) overlay.hidden = true;
  }

  // --- карточка «Диспетчер стендов» (kind=hub) ---
  //
  // Два режима — exe (frozen, самообновление) и pip (только команда + перезапуск).
  // Развилку сообщает канал (`status.hub.mode`/`status.hub.frozen`), страница её не
  // угадывает по User-Agent или чему-то ещё локальному.

  function hubBlock(status) {
    return (status && status.hub) || {};
  }

  // exe-сборка (frozen) — это поставка установщика BPMkit, pip к ней
  // не применим ВОВСЕ (решение владельца: «в версии, установленной из
  // установщика, в меню обновления не должно быть команды pip и кнопки
  // копирования»). Признак берём у канала: `frozen`, а у старого канала без
  // этого поля — `mode === "exe"` (его пишет check_hub только для frozen).
  function hubIsFrozen(hub) {
    return !!(hub && (hub.frozen || hub.mode === "exe"));
  }

  /** Подпись способа установки рядом с версией: «X · установщик» для exe,
   * «X · pip» для pip-установки. */
  function hubVersionLabel(current, frozen) {
    if (!current) return "версия неизвестна";
    return `${current} · ${frozen ? "установщик" : "pip"}`;
  }

  // подсказка двухшагового «Скачать → Установить» и дефолтная
  // подпись «обновляется установщиком» — один источник текста, чтобы
  // renderHubRow не хранил строки в двух местах (и чтобы тесты цеплялись за
  // константу, а не за байты HTML). Объявлены ВНУТРИ renderHubRow: тесты
  // вырезают тело функции и исполняют его без внешнего контекста.
  /** «Диспетчер обновляется…» — только пока помощник запущен, исход не отказ и его
   * целевая версия НОВЕЕ запущенной. Запись о запуске переживает перезапуск (состояние
   * канала на диске): после установки установщиком или ручного перезапуска новой
   * версией оверлей висел вечно (клиент 08.12.2026, 0.12.38 «последняя»). */
  function hubSelfUpdateWaiting(hub, current, failed) {
    return hubSelfUpdatePhase(hub, current, failed) === "waiting";
  }

  /** "" (обновления нет или оно состоялось) | "waiting" | "lost". Помощник мог упасть,
   * не записав исхода, — тогда ждать его бессрочно нельзя: через 5 минут (ожидание
   * выхода — 60 с, подмена — секунды) исход считается неизвестным. */
  function hubSelfUpdatePhase(hub, current, failed) {
    const LIMIT_MS = 300000;
    const launched = (hub && hub.self_update_launched) || null;
    if (failed || !launched || !launched.pid) return "";
    if (launched.version && current && !isNewerVersion(launched.version, current)) return "";
    const age = Date.now() - new Date(launched.launched_at || "").getTime();
    return age >= -LIMIT_MS && age <= LIMIT_MS ? "waiting" : "lost";
  }

  function renderHubRow(status) {
    const HUB_TWO_STEP_HINT = "Два шага: нажмите «Скачать», затем «Установить».";
    const HUB_INSTALLER_DEFAULT_NOTE = "Обновление — установщиком BPMkit";
    const hub = hubBlock(status);
    const frozen = hubIsFrozen(hub);
    const current = hub.current || hubVersion || "";
    const latest = hub.known_latest || "";
    const staged = (hub.staged && hub.staged.version) || "";
    // тот же принцип, что у MCP — поле канала `update_available`
    // (стейджинг ИЛИ известная более новая), не пересчёт на глаз.
    const hasNew = !!hub.update_available;

    const currentEl = byId("upd-hub-current");
    if (currentEl) currentEl.textContent = hubVersionLabel(current, frozen);
    if (hasNew) setChip("upd-hub-chip", "new", `доступна ${staged || latest}`, "");
    else if (hub.status === "error") setChip("upd-hub-chip", "err", "ошибка", String(hub.detail || "ошибка проверки"));
    // «последняя» -- только по факту успешной проверки; без неё честно
    // «не проверялась» (раньше любой диспетчер с номером версии был «последней»).
    else if (hub.status === "skipped") setChip("upd-hub-chip", null, "не опубликован", String(hub.detail || ""));
    else if (current && hub.checked_at && hub.status === "ok") setChip("upd-hub-chip", "ok", "последняя", "");
    else if (current) setChip("upd-hub-chip", null, "не проверялась", "Нажмите «Проверить обновления»");
    else setChip("upd-hub-chip", null, "", "");

    const applyBtn = byId("upd-hub-apply-btn");
    const stageBtn = byId("upd-hub-stage-btn");
    const pipBox = byId("upd-hub-pip");
    const pipCopyBtn = byId("upd-hub-pip-copy-btn");
    const installerNote = byId("upd-hub-installer-note");
    if (!frozen) {
      if (installerNote) installerNote.hidden = true;
      // pip-установка: канал не подменяет себя — только команда pip (перезапуск
      // живёт в настройках, не в этом окне — правка владельца).
      if (applyBtn) applyBtn.hidden = true;
      if (stageBtn) stageBtn.hidden = true;
      // строка с `<code>`-командой — ТОЛЬКО когда есть что ставить.
      // 02.10.2026: иконка копирования стоит рядом с командой — команда видна
      // всегда в pip-режиме вместе с ней.
      if (pipBox) pipBox.hidden = false;
      // правка владельца: иконка «копировать» — ВСЕГДА в pip-режиме,
      // независимо от того, есть новая версия или нет (её ждут и просто «на
      // всякий случай», не только рядом с объявленным обновлением).
      if (pipCopyBtn) pipCopyBtn.hidden = false;
      if (currentEl) {
        currentEl.title = "Программа (standkit-hub), pip-установка. Обновление — командой pip, не диспетчером";
      }
    } else {
      // exe — ни команды pip, ни иконки копирования; только канал
      // издателя (Скачать → Установить), а когда ставить нечего — подсказка,
      // что эта сборка обновляется установщиком BPMkit.
      if (pipBox) pipBox.hidden = true;
      if (pipCopyBtn) pipCopyBtn.hidden = true;
      if (stageBtn) {
        stageBtn.hidden = !(hasNew && !staged);
      }
      if (applyBtn) {
        applyBtn.hidden = !staged;
        if (staged && !companionBusy && applyBtn.dataset.idleLabel === undefined) {
          applyBtn.textContent = `Установить ${staged}`;
        }
      }
      if (installerNote) {
        if (hasNew && !staged) {
          // подсказка двух шагов видна ИМЕННО тогда, когда человеку
          // нужен следующий шаг (скачать) — раньше `hasNew` её прятал, и
          // «Скачать → Установить» оставался необъяснённым.
          installerNote.hidden = false;
          installerNote.textContent = HUB_TWO_STEP_HINT;
        } else if (staged) {
          installerNote.hidden = true;
        } else {
          installerNote.hidden = false;
          installerNote.textContent = HUB_INSTALLER_DEFAULT_NOTE;
        }
      }
      if (currentEl) {
        currentEl.title = "Диспетчер стендов из установщика BPMkit. Обновление — кнопками канала (Скачать → Установить) или новым установщиком BPMkit";
      }
    }

    // исход помощника самообновления. Ненулевой rc — самообновление
    // не удалось: «Диспетчер обновляется…» не должен висеть вечно, вместо
    // него — честная причина с путём к журналу и кнопкой «Обновить установщиком».
    // Блок стоит ВНЕ строк редакций: сразу после перезапуска сводки лицензии ещё
    // нет, окно показывает свободный вид, и внутри платных строк отказ не виден.
    const outcome = (hub && hub.self_update_outcome) || null;
    const selfUpdateFailed = !!(outcome && outcome.rc !== 0);
    const selfUpdateLost = hubSelfUpdatePhase(hub, current, selfUpdateFailed) === "lost";
    const waitNote = byId("upd-hub-wait-note");
    if (waitNote) {
      waitNote.hidden = !hubSelfUpdateWaiting(hub, current, selfUpdateFailed);
    }
    const failNote = byId("upd-hub-selfupdate-fail");
    if (failNote) {
      failNote.hidden = !(selfUpdateFailed || selfUpdateLost);
      const failTitle = byId("upd-hub-selfupdate-fail-title");
      if (failTitle) {
        failTitle.textContent = selfUpdateLost
          ? "Чем кончилось обновление диспетчера, неизвестно."
          : "Обновление диспетчера не удалось.";
      }
      const failText = byId("upd-hub-selfupdate-fail-text");
      if (failText) {
        failText.textContent = selfUpdateLost
          ? `Работает прежняя ${current}. Нажмите «Обновить установщиком».`
          : "Нажмите «Обновить установщиком».";
      }
      const failMore = byId("upd-hub-selfupdate-fail-more");
      if (failMore) {
        const logText = `Журнал: ${(hub.self_update_launched && hub.self_update_launched.log) || "—"}`;
        failMore.textContent = selfUpdateFailed
          ? `${outcome.reason || "неизвестная причина"}. ${logText}`
          : logText;
      }
    }
    const installerBtn = byId("upd-hub-installer-btn");
    if (installerBtn) installerBtn.hidden = !(selfUpdateFailed || selfUpdateLost);
    setDetail("upd-hub-detail", hub.status === "error" && hub.detail
      ? "Проверка не удалась — нажмите «Проверить обновления»." : "", String(hub.detail || ""));
  }

  // --- карточка «Скиллы и плагин» (kind=skills) ---

  function skillsBlock(status) {
    return (status && status.skills) || {};
  }

  function installBlock(status) {
    return (status && status.install) || {};
  }

  function renderSkillsRow(status) {
    const skl = skillsBlock(status);
    const install = installBlock(status);
    const current = (skl.installed && skl.installed.version) || "";
    const latest = skl.known_latest || "";
    const staged = (skl.staged && skl.staged.version) || "";
    // поле канала, тот же принцип, что у MCP/диспетчера.
    const hasNew = !!skl.update_available;

    const currentEl = byId("upd-skills-current");
    if (currentEl) {
      currentEl.textContent = current || "версия неизвестна";
      //: фолбэк на версию запущенного MCP, когда честного
      // installed.json ещё нет — тот же принцип, что у current_version_source MCP.
      currentEl.title = skl.installed_source === "running"
        ? "Приближённо: версия запущенного MCP (installed.json ещё не записан)"
        : "";
    }
    if (hasNew) setChip("upd-skills-chip", "new", `доступна ${staged || latest}`, "");
    else if (skl.status === "error") setChip("upd-skills-chip", "err", "ошибка", String(skl.detail || "ошибка проверки"));
    else if (current) setChip("upd-skills-chip", "ok", "актуально", "");
    else setChip("upd-skills-chip", null, "", "");

    // Харнессы, у которых скиллы установлены — списком через « · » в самой
    // статус-строке (макет владельца), вместо отдельного <ul>.
    const clientsEl = byId("upd-skills-clients");
    const harnesses = (install.clients || []).filter((c) => c.skills_installed);
    if (clientsEl) {
      clientsEl.textContent = harnesses.length
        ? harnesses.map((c) => c.name || c.id).join(" · ")
        : "";
      clientsEl.title = install.plugin_dir ? `Папка плагина: ${install.plugin_dir}` : "";
    }
    // правка владельца: «Папка плагина» — иконка, путь виден только
    // подсказкой title (кнопка сама по себе — универсальный текст-заглушка,
    // пока путь неизвестен, точный путь дописывается тем же способом, что и
    // у clientsEl выше).
    const openFolderBtn = byId("upd-skills-open-folder-btn");
    if (openFolderBtn) {
      openFolderBtn.title = install.plugin_dir
        ? `Открыть папку плагина: ${install.plugin_dir}`
        : "Открыть папку плагина";
    }
    // (правка владельца): одна ссылка «как установить плагин и скиллы» на
    // сводный раздел кукбука BPMkit (#plugin-skills) — там и плагин, и все харнессы.

    const applyBtn = byId("upd-skills-apply-btn");
    if (applyBtn) {
      // кнопка — только когда есть что применять.
      // Одна кнопка за раз: не скачано — «Скачать», скачано — «Обновить скиллы».
      applyBtn.hidden = !(hasNew && staged);
      if (staged && !companionBusy && applyBtn.dataset.idleLabel === undefined) {
        applyBtn.textContent = `Обновить скиллы ${staged}`;
      } else if (!companionBusy && applyBtn.dataset.idleLabel === undefined) {
        applyBtn.textContent = "Обновить скиллы";
      }
    }
    const stageBtn = byId("upd-skills-stage-btn");
    if (stageBtn) stageBtn.hidden = !(hasNew && !staged);

    setDetail("upd-skills-detail", skl.status === "error" && skl.detail
      ? "Проверка не удалась — нажмите «Проверить обновления»." : "", String(skl.detail || ""));
  }

  // --- «Диспетчер стендов» по PyPI в СВОБОДНОЙ редакции (нет лицензии/
  // Companion) — GET/POST /api/hub/self-version, работает без канала издателя
  // вовсе (см. докстринг standkit_hub/self_version.py). ---

  let lastSelfVersion = null;

  function selfVersionBlock() {
    return lastSelfVersion || {};
  }

  function renderSelfVersionRow(data) {
    lastSelfVersion = data || null;
    const currentEl = byId("upd-self-current");
    const mode = data && data.mode;
    const frozen = mode === "frozen";
    const current = (data && data.current) || "";
    if (currentEl) currentEl.textContent = hubVersionLabel(current, frozen);
    const latest = (data && data.latest) || "";
    const hasNew = !!(data && data.update_available);
    const installerNote = byId("upd-self-installer-note");
    if (installerNote) installerNote.hidden = !frozen;
    if (frozen) {
      // exe по PyPI не сверяется вовсе (сервер его и не спрашивает) —
      // чип «последняя» был бы обещанием проверки, которой не было. Честно:
      // без чипа, с подсказкой «обновление — установщиком BPMkit».
      setChip("upd-self-chip", null, "", "");
    } else if (hasNew) {
      setChip("upd-self-chip", "new", `доступна ${latest}`, "");
    } else if (data && data.error) {
      setChip("upd-self-chip", "err", "ошибка", String(data.error));
    } else if (current) {
      setChip("upd-self-chip", "ok", "последняя", "");
    } else {
      setChip("upd-self-chip", null, "", "");
    }
    setDetail("upd-self-detail",
      data && data.error ? "Проверка не удалась — нажмите «Проверить обновления»." : "",
      data && data.error ? String(data.error) : "");

    const pipBox = byId("upd-self-pip");
    const pipCmd = byId("upd-self-pip-cmd");
    if (pipBox) pipBox.hidden = frozen;
    if (pipCmd && !frozen) pipCmd.textContent = (data && data.pip_command) || "python -m pip install -U standkit";

    // правка владельца: та же иконка-копия, что в платной редакции —
    // ВСЕГДА видна в pip-режиме (не только при доступной версии), скрыта в
    // режиме установщика (frozen, там pip ни при чём). Кнопки «Перезапустить»
    // в окне больше нет — перезапуск живёт в настройках.
    const pipCopyBtn = byId("upd-self-pip-copy-btn");
    if (pipCopyBtn) pipCopyBtn.hidden = frozen;
  }

  async function refreshSelfVersion(options) {
    const quiet = !!(options && options.quiet);
    try {
      const data = await apiGet("/api/hub/self-version");
      renderSelfVersionRow(data);
      renderUpdatesBadge(lastCompanionStatus);
    } catch (e) {
      if (!quiet) {
        setNote(byId("updates-error"), describeApiError(e));
      }
    }
  }

  async function runSelfVersionCheck(btn) {
    const errorEl = byId("updates-error");
    if (errorEl) errorEl.textContent = "";
    const statusEl = byId("updates-check-status");
    if (statusEl) statusEl.textContent = "";
    setButtonBusy(btn, "Проверяем…");
    try {
      const data = await apiSend("POST", "/api/hub/self-version/check", {});
      renderSelfVersionRow(data);
      renderUpdatesBadge(lastCompanionStatus);
      // «проверено …» показывает строка updates-checked-at — второй раз не пишем.
      applyUpdatesEditionView();
    } catch (e) {
      setNote(errorEl, describeApiError(e));
    } finally {
      clearButtonBusy(btn);
    }
  }

  let hubPhaseTimer = null;

  /** Пока окно показывает «Диспетчер обновляется…», перечитывать статус: открытое окно
   * само не опрашивается и строка пережила бы свой срок. */
  function scheduleHubPhaseRefresh(status) {
    clearTimeout(hubPhaseTimer);
    const hub = hubBlock(status) || {};
    const failed = !!(hub.self_update_outcome && hub.self_update_outcome.rc !== 0);
    if (hubSelfUpdateWaiting(hub, hub.current || "", failed)) {
      hubPhaseTimer = setTimeout(() => refreshCompanionStatus({ quiet: true }), 15000);
    }
  }

  function renderCompanionStatus(status, asked) {
    if (asked && asked < companionStatusSeq) return; // поздний ответ на более ранний запрос
    lastCompanionStatus = status;
    // Без номера -- ответ действия над каналом: он свежий на момент прихода.
    companionStatusSeq = asked || ++mcpDataSeq;
    companionAvailable = true;
    byId("updates-note").hidden = true;

    const enabled = status.enabled !== false && (status.settings || {}).enabled !== false;
    const note = byId("updates-note");
    if (!enabled) {
      note.hidden = false;
      note.textContent = COMPANION_DISABLED_REASON + ".";
    }

    renderPatternsRow(status);
    renderMcpRow(status);
    renderHubRow(status);
    renderSkillsRow(status);
    renderUpdateModeRow(status);
    renderUpdatesBadge(status);
    updateCompanionActions(status);
    if (document.querySelector('.settings-pane[data-pane="mcp"].active')) renderMcpPane();
    maybeNotifyUpdates(status);
    if (updatesDialogIsOpen()) {
      applyUpdatesEditionView();
      const checked = releasesBlock(status);
      if (checked.status === "error" && checked.error_kind === "offline") scheduleOfflineRecheck();
    }
    renderStagingProgress(status);
    scheduleHubPhaseRefresh(status);

    const rel = releasesBlock(status);
    byId("updates-checked-at").textContent = rel.last_check_at
      ? `проверено ${describeMoment(rel.last_check_at)}`
      : "";
    updateStatuslinePatterns(status);
  }

  // почему «Установить» недоступна, когда причина не «нечего ставить», а
  // «эту версию тихо не поставить» — тот же класс отказа, что `ChannelError(kind=
  // "requires_installer")` у канала, только сформулированный для кнопки, а не для лога.
  // Статическая `COMPANION_ACTION_REASONS` не подходит: для `apply_update` там уже есть
  // текст на случай «ничего не скачано», и он неверен, когда файл как раз ЕСТЬ, но
  // именно эту версию канал не подменит никогда (см. `releases.staged_requires_installer`).
  function actionUnavailableReason(action, status) {
    if (action === "apply_update" || action === "stage_update") {
      const rel = releasesBlock(status);
      const latest = rel.known_latest || "";
      const current = rel.current_version || "";
      // только посегментное «больше», не строковое неравенство.
      const hasNew = isNewerVersion(latest, current);
      if (hasNew && rel.requires_installer) {
        return "Эта версия ставится установщиком — тихая доставка невозможна. " +
          "Скачайте новую поставку у издателя BPMkit и запустите установку.";
      }
      // явная причина вместо общей фразы — версия известна, но не скачана.
      if (action === "apply_update" && rel.update_available && !rel.requires_installer &&
          !rel.staged_version) {
        const view = mcpUpdateView(status);
        if (view.detail) return view.detail;
      }
    }
    return COMPANION_ACTION_REASONS[action] || "Сейчас действие недоступно";
  }

  function updateCompanionActions(status) {
    const allowed = (status && status.actions) || {};
    const enabled = !status || status.enabled !== false;
    // самообновление диспетчера не удалось — «Установить» гаснет
    // по факту (нельзя молча предлагать повторить то, что только что не
    // удалось), пока человек не обновит установщиком или не поднимет права.
    const hubOutcome = (hubBlock(status) || {}).self_update_outcome;
    const hubSelfUpdateFailed = !!(hubOutcome && hubOutcome.rc !== 0);
    const hubPhase = hubSelfUpdatePhase(hubBlock(status), (hubBlock(status) || {}).current || "",
      hubSelfUpdateFailed);
    document.querySelectorAll("[data-companion-action]").forEach((btn) => {
      const action = btn.dataset.companionAction;
      const locked = updatesLocked();
      const pending = licenseUnknownText();
      const ok = allowed[action] === true && !companionBusy && !locked && !pending;
      btn.disabled = !ok || (action === "apply_hub" && (hubSelfUpdateFailed || hubPhase !== ""));
      if (action === "apply_hub" && hubSelfUpdateFailed) {
        btn.title = "Самообновление не удалось — обновите установщиком" +
          (hubOutcome.rc === 2 ? " или перезапустите с правами администратора" : "");
      } else if (action === "apply_hub" && hubPhase) {
        btn.title = hubPhase === "waiting"
          ? "Диспетчер уже обновляется"
          : "Исход прошлого самообновления неизвестен — обновите установщиком";
      } else if (locked) {
        btn.title = `${updatesLockReason()} — действие недоступно`;
      } else if (pending) {
        btn.title = `${pending}, подождите`;
      } else if (companionBusy) {
        btn.title = "Дождитесь завершения текущего действия";
      } else if (!enabled) {
        btn.title = COMPANION_DISABLED_REASON;
      } else if (allowed[action] !== true) {
        btn.title = actionUnavailableReason(action, status);
      } else {
        btn.title = "";
      }
    });
  }

  function showCompanionUnavailable(message) {
    companionAvailable = false;
    lastCompanionStatus = null;
    const note = byId("updates-note");
    if (note) {
      // Точку в конце ставим сами: серверный текст — это заголовок причины, он
      // приходит без завершающей точки, и без неё две фразы слипаются в одну.
      const reason = String(message || "").trim().replace(/[.\s]+$/, "");
      // (макет владельца 24.09.2026): в бесплатной редакции отдельную
      // плашку не показываем — её смысл несёт строка-замок под диспетчером;
      // причину (серверный текст) оставляем подсказкой на ней.
      note.hidden = true;
      note.textContent = "";
      const lock = byId("upd-lock");
      if (lock) lock.title = `${reason}. Управление стендами работает без канала обновлений.`;
    }
    const badge = byId("updates-badge");
    if (badge) badge.hidden = true;
    updateStatuslinePatterns(null);
    renderUpdatesBadge(null);
    if (updatesDialogIsOpen()) applyUpdatesEditionView();
  }

  async function refreshCompanionStatus(options) {
    const quiet = !!(options && options.quiet);
    const errorEl = byId("updates-error");
    if (!errorEl) return;
    if (!quiet) errorEl.textContent = "";
    const asked = ++mcpDataSeq;
    try {
      const data = await apiGet("/api/companion/status");
      renderCompanionStatus(data, asked);
    } catch (e) {
      if (e && e.status === 503 && e.data && e.data.edition === "free") {
        // Не ошибка: так свободная редакция сообщает, что канала здесь нет.
        showCompanionUnavailable(e.data.error || "Канал обновлений недоступен.");
        errorEl.textContent = "";
        return;
      }
      if (!quiet) setNote(errorEl, describeApiError(e));
    }
  }

  // Фоновое скачивание найденной версии: проверка отвечает сразу, а канал качает в потоке
  // и отдаёт ход в `status.staging`. Строка статуса показывает ход, кнопки не блокируются.
  const STAGING_POLL_MS = 3000;
  let stagingPollTimer = null;
  let stagingSeenRunning = false;

  function stagingErrorText(error) {
    if (!error || typeof error !== "object") return "";
    return String(error.message || error.title || error.detail || error.kind || "").trim();
  }

  function renderStagingProgress(status) {
    const staging = status && status.staging;
    const line = byId("updates-check-status");
    if (!line) return;
    // «Скачана» -- по тому же правилу и из того же ответа, что строка MCP: отметка
    // `staging.running` снимается позже записи о файле, а бывает и пропадает из ответа.
    const view = mcpUpdateView(status);
    const ready = view.state === "staged_installer" ? pendingInstaller(status).version
      : view.state === "staged_binary" ? releasesBlock(status).staged_version : "";
    const sameFile = !staging || ((staging.kind === "release" || staging.kind === "installer") &&
      (!staging.version || staging.version === ready));
    if (stagingSeenRunning && !companionBusy && sameFile && (ready || !staging) &&
        !(staging && staging.error)) {
      line.textContent = ready ? `Версия ${ready} скачана и проверена` : "";
      if (!staging || !staging.running) {
        stagingSeenRunning = false;
        return;
      }
    }
    if (!staging) return;
    const version = String(staging.version || "").trim();
    const owner = staging.kind === "hub" ? " диспетчера"
      : staging.kind === "skills" ? " скиллов" : "";
    if (staging.running) {
      stagingSeenRunning = true;
      const found = version ? `Доступна версия${owner} ${version}` : `Доступна новая версия${owner}`;
      if (!companionBusy && !(ready && sameFile)) line.textContent = `${found} — скачиваем…`;
      if (!stagingPollTimer) {
        stagingPollTimer = setTimeout(() => {
          stagingPollTimer = null;
          refreshCompanionStatus({ quiet: true });
        }, STAGING_POLL_MS);
      }
      return;
    }
    if (!stagingSeenRunning || companionBusy) return;
    stagingSeenRunning = false;
    if (staging.error && staging.error.kind === "offline" && updatesDialogIsOpen()) {
      scheduleOfflineRecheck();
    }
    if (staging.reason === "up_to_date") {
      line.textContent = "Установлена актуальная версия — скачивать нечего";
      return;
    }
    const reason = stagingErrorText(staging.error);
    const label = version ? `версию${owner} ${version}` : `обновление${owner}`;
    line.textContent = reason
      ? `Не удалось скачать ${label}: ${reason}`
      : `Версия${owner} ${version || "обновления"} скачана и проверена`;
  }

  // Надпись «бэкенд недоступен» перепроверяется сама, пока окно открыто: связь вернулась --
  // надпись уходит без нажатий. Пауза плюс ответ проверки укладываются в минуту.
  const OFFLINE_RECHECK_MS = 20000;
  let offlineRecheckTimer = null;
  let offlineNoteShown = false;

  function isOfflineError(e) {
    return !!(e && e.data && e.data.kind === "offline");
  }

  function scheduleOfflineRecheck() {
    offlineNoteShown = true;
    if (offlineRecheckTimer) return;
    offlineRecheckTimer = setTimeout(() => {
      offlineRecheckTimer = null;
      return offlineRecheck();
    }, OFFLINE_RECHECK_MS);
  }

  function stopOfflineRecheck() {
    clearTimeout(offlineRecheckTimer);
    offlineRecheckTimer = null;
    offlineNoteShown = false;
  }

  async function offlineRecheck() {
    const errorEl = byId("updates-error");
    if (!updatesDialogIsOpen()) {
      stopOfflineRecheck();
      errorEl.textContent = "";
      return;
    }
    if (companionBusy || !licenseChannelOk()) {
      scheduleOfflineRecheck();
      return;
    }
    let data;
    try {
      data = await apiSend("POST", COMPANION_ACTION_PATHS.check_update, {});
    } catch (e) {
      if (!offlineNoteShown) return; // человек уже нажал другое действие
      if (isOfflineError(e) || isNetworkError(e)) {
        scheduleOfflineRecheck();
        return;
      }
      stopOfflineRecheck();
      setNote(errorEl, describeApiError(e));
      return;
    }
    if (!offlineNoteShown) return;
    stopOfflineRecheck();
    errorEl.textContent = "";
    const result = data.result || data;
    if (result.reason !== "staging_in_progress") {
      byId("updates-check-status").textContent = checkUpdateOutcomeText(data);
    }
    if (result.staging) stagingSeenRunning = true;
    refreshPatternsStats();
    if (data.status) renderCompanionStatus(data.status);
  }

  /** Итог «Проверить обновления» одной фразой: версия найдена / актуально. */
  function checkUpdateOutcomeText(data) {
    const res = data && typeof data === "object" ? (data.result || data) : {};
    const latest = String(res.latest || "").trim();
    if (res.available && latest) return `Доступна версия ${latest}`;
    if (res.available === false) return "Установлена актуальная версия";
    return "Проверка выполнена";
  }

  async function runCompanionAction(action, btn) {
    const path = COMPANION_ACTION_PATHS[action];
    if (!path) return;
    if (action === "apply_update") {
      const stagedVersion = releasesBlock(lastCompanionStatus).staged_version;
      if (!(await confirmPausedInstall(lastCompanionStatus, stagedVersion))) return;
    }
    const errorEl = byId("updates-error");
    stopOfflineRecheck();
    errorEl.textContent = "";
    byId("updates-check-status").textContent = "";
    companionBusy = true;
    setButtonBusy(btn, COMPANION_ACTION_BUSY[action] || "Выполняется…");
    updateCompanionActions(null);
    try {
      // Версию не запрашиваем: «Установить» и «Откатить» без неё берут
      // подготовленную версию и последний бэкап соответственно — ровно то, чего
      // ждёт человек, нажавший кнопку.
      const data = await apiSend("POST", path, {});
      if (action === "stage_installer" && data && ((data.result || data).reason === "up_to_date")) {
        if (btn.id !== "upd-hub-installer-btn") toast("Установлена актуальная версия — скачивать нечего");
      } else if (data && ((data.result || data).reason === "staging_in_progress")) {
        toast("Скачивание уже идёт — дождитесь завершения");
      } else if (data && ((data.result || data).reason === "staging_started")) {
        // Файл качается в фоне: ход и исход покажет строка статуса.
        toast("Скачивание началось");
      } else {
        toast(COMPANION_ACTION_DONE[action] || "Готово");
      }
      if (action === "check_update" && (data.result || data).reason !== "staging_in_progress") {
        // Строка «Проверяем…» заменяется итогом проверки, а не молчит до перерисовки.
        const statusLine = byId("updates-check-status");
        if (statusLine) statusLine.textContent = checkUpdateOutcomeText(data);
      }
      if (action === "check_update") {
        // «проверено …» — в строке updates-checked-at (обновит renderCompanionStatus).
        // Сверка индекса паттернов запущена каналом в фоне — перечитываем её статус.
        refreshPatternsStats();
      }
      // исход скачивания, которое успело кончиться до первого опроса, тоже показываем
      if (data && (data.result || data).staging) stagingSeenRunning = true;
      if (data && data.status) {
        companionBusy = false;
        clearButtonBusy(btn);
        renderCompanionStatus(data.status);
      }
    } catch (e) {
      setNote(errorEl, describeApiError(e));
      if (isOfflineError(e)) scheduleOfflineRecheck();
    } finally {
      companionBusy = false;
      clearButtonBusy(btn);
      // Свежий статус после ЛЮБОГО исхода: отказ мог изменить состояние
      // (например, снять подготовленное обновление), и кнопки обязаны это
      // отразить, а не остаться в картине «до».
      await refreshCompanionStatus({ quiet: true });
    }
  }

  // exe-сборка (frozen) в ТЕКУЩЕМ виде окна «Обновления». Платный вид знает
  // frozen из канала (hub.frozen / hub.mode === "exe"), свободный — из
  // self-version (mode === "frozen"; сервер для exe PyPI не спрашивает).
  function updatesHubIsFrozen() {
    if (lastCompanionStatus && hubIsFrozen(hubBlock(lastCompanionStatus))) return true;
    return !!(lastSelfVersion && lastSelfVersion.mode === "frozen");
  }

  // Логика кнопки «Проверить обновления»: платная редакция с действующей
  // лицензией — канал издателя; exe без лицензии — честное «обновите
  // установщиком» (PyPI для exe бессмысленна); pip без лицензии — self-version.
  function onUpdatesCheckClick(btn) {
    if (companionAvailable && licenseChannelOk()) return runCompanionAction("check_update", btn);
    if (companionAvailable && licenseUnknownText()) {
      toast(`${licenseUnknownText()} — повторите немного позже`);
      return undefined;
    }
    if (updatesHubIsFrozen()) {
      toast("Канал издателя недоступен без действующей лицензии — обновите BPMkit установщиком");
      return undefined;
    }
    return runSelfVersionCheck(btn);
  }

  function setupUpdatesDialog() {
    const modeSelect = byId("upd-mode-select");
    if (modeSelect) {
      modeSelect.addEventListener("change", () => saveUpdateMode(modeSelect.value));
    }
    document.querySelectorAll("[data-companion-action]").forEach((btn) => {
      // «Проверить [обновления]» в подвале несёт data-companion-action
      // ТОЛЬКО ради контракта «каждая кнопка канала — известное действие»
      // (test_companion_buttons_match_api_routes) — её реальный обработчик ниже
      // умеет выбирать между каналом издателя и self-version по редакции окна.
      if (btn.id === "updates-check-btn") return;
      // «Установить обновление» установщиком и «Обновить диспетчер» — свои
      // сценарии: предпросмотр/подтверждение, ожидание перезапуска.
      btn.addEventListener("click", () => {
        const action = btn.dataset.companionAction;
        if (btn.id === "upd-hub-installer-btn") return repairHubByInstaller(btn);
        if (action === "apply_installer") return installUpdateFlow(btn);
        if (action === "apply_hub") return applyHubFlow(btn);
        return runCompanionAction(action, btn);
      });
    });
    // команда pip — только «Копировать», сам pip диспетчер не
    // запускает. Общий обработчик для платной (upd-hub-pip-*) и свободной
    // (upd-self-pip-*) карточек — тот же UX, разные id разметки.
    ["upd-hub-pip-copy-btn", "upd-self-pip-copy-btn"].forEach((btnId) => {
      const pipCopyBtn = byId(btnId);
      if (!pipCopyBtn) return;
      pipCopyBtn.addEventListener("click", async () => {
        // В exe-сборке копировать pip нечего — даже если кнопку
        // кто-то откроет (старая разметка/кэш), команду не отдаём.
        if (pipCopyBtn.hidden) return;
        const cmdId = btnId === "upd-hub-pip-copy-btn" ? "upd-hub-pip-cmd" : "upd-self-pip-cmd";
        const cmdEl = byId(cmdId);
        const text = cmdEl ? cmdEl.textContent : "";
        try {
          await navigator.clipboard.writeText(text);
          toast("Скопирована команда обновления диспетчера. Выполните её в терминале " +
            "(PowerShell или cmd) и перезапустите диспетчер.");
        } catch (e) {
          toast("Не удалось скопировать — выделите текст вручную");
        }
      });
    });
    // правка владельца: кнопки «Перезапустить» в окне «Обновления» больше
    // нет — перезапуск диспетчера живёт в настройках (version-skew-restart-btn и
    // соседи, см. setupSettingsPane), поэтому здесь для них нет обработчика.
    // «Папка плагина» — фиксированная цель "plugin", путь строит хаб.
    document.querySelectorAll("[data-hub-open-folder]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const target = btn.dataset.hubOpenFolder;
        try {
          const data = await apiSend("POST", "/api/hub/open-folder", { target });
          if (!data || !data.ok) toast((data && data.message) || "Не удалось открыть папку");
        } catch (e) {
          toast(describeApiError(e));
        }
      });
    });
    const installOverlayCloseBtn = byId("install-overlay-close-btn");
    if (installOverlayCloseBtn) installOverlayCloseBtn.addEventListener("click", hideInstallOverlay);
    byId("btn-updates").addEventListener("click", openUpdatesDialog);
    document.querySelectorAll("[data-whatsnew-open]").forEach((btn) => {
      btn.addEventListener("click", openWhatsNew);
    });
    const whatsNewClose = byId("whatsnew-close-btn");
    if (whatsNewClose) whatsNewClose.addEventListener("click", closeWhatsNew);
    const whatsNewOverlay = byId("whatsnew-overlay");
    if (whatsNewOverlay) {
      whatsNewOverlay.addEventListener("click", (e) => {
        if (e.target === whatsNewOverlay) closeWhatsNew();
      });
    }
    // Escape закрывает только «Что нового», окно «Обновления» под ней остаётся.
    document.addEventListener("keydown", (e) => {
      const ov = byId("whatsnew-overlay");
      if (e.key === "Escape" && ov && !ov.hidden) {
        e.stopImmediatePropagation();
        closeWhatsNew();
      }
    }, true);
    byId("updates-close-btn").addEventListener("click", closeUpdatesDialog);
    // одна кнопка «Проверить [обновления]» в подвале — платная редакция
    // дёргает канал издателя, свободная — self-version force-check. Но exe-
    // сборка (frozen) без действующей лицензии НЕ уходит в PyPI: сервер для
    // exe PyPI не спрашивает вовсе (self-version возвращает mode=frozen без
    // сети) — вместо бесполезной проверки честное «обновите установщиком».
    const checkBtn = byId("updates-check-btn");
    if (checkBtn) {
      checkBtn.addEventListener("click", () => onUpdatesCheckClick(checkBtn));
    }
    bindOverlayDismiss(byId("updates-overlay"), closeUpdatesDialog);
    document.addEventListener("keydown", (evt) => {
      if (evt.key === "Escape" && updatesDialogIsOpen()) closeUpdatesDialog();
    });
  }

  // --- лицензия BPMkit ---
  //
  // Хаб — тонкий прокси к CLI самого MCP (см. standkit_hub/license_api.py), а
  // экран лицензии — тонкий клиент этого прокси: своей трактовки состояния у
  // него нет, он показывает пришедший `status` и считает по `days_left`,
  // насколько громко об этом говорить.

  const LICENSE_POLL_MS = 600000; // 10 минут: срок меряется днями, чаще незачем
  const LICENSE_CRIT_STATUSES = ["expired", "revoked"];
  const LICENSE_UNKNOWN_STATUSES = ["none", "unavailable"];
  const LICENSE_CHANNEL_STATUSES = ["valid", "expiring"];
  const LICENSE_CRIT_SEEN_KEY = "standkit_license_crit_seen";
  // модалка «не может подтвердить лицензию» показывается при КАЖДОЙ загрузке
  // страницы, пока ``activation_notice_level`` непустой (ничего не запоминаем в
  // хранилище браузера); внутри одной загрузки — один раз, не на каждом опросе.
  let activationNoticeShownThisLoad = false;
  // автозапуск пробы связи — один раз на неудачную попытку активации.
  const LICENSE_PROBE_DONE_KEY = "standkit_license_probe_done";

  const LICENSE_STATE_LABELS = {
    valid: ["действует", "lic-ok"],
    expiring: ["истекает", "lic-warn"],
    expired: ["истекла", "lic-crit"],
    revoked: ["отозвана", "lic-crit"],
    invalid: ["не принята", "lic-crit"],
  };

  const LICENSE_SOURCE_LABELS = {
    keyring: "хранилище ключей ОС",
    env: "переменная окружения",
    file: "файл лицензии",
    "env-file": "файл из переменной окружения",
    "well-known-file": "файл лицензии рядом с MCP",
    "state-cache": "кэш последней успешной проверки",
  };

  let lastLicense = null;

  function licenseCritSeen(key) {
    try {
      return sessionStorage.getItem(LICENSE_CRIT_SEEN_KEY) === key;
    } catch (e) {
      // Приватный режим / отключённое хранилище: показать окно один раз за
      // загрузку страницы всё равно лучше, чем не показать вовсе.
      return false;
    }
  }

  function rememberLicenseCrit(key) {
    try {
      sessionStorage.setItem(LICENSE_CRIT_SEEN_KEY, key);
    } catch (e) {
      /* см. licenseCritSeen */
    }
  }

  function closeLicenseCritModal() {
    const overlay = byId("license-crit-overlay");
    if (overlay) overlay.hidden = true;
  }

  /**
   * тексты истёкшей лицензии по причине (``expired_cause`` сводки MCP —
   * вычисляется вместе с ``verify_license``, хаб её не выводит сам).
   *
   * activation_window — ключ «N дней с первой активации» не активирован на этом
   * компьютере до ``activate_by``: дата — ``expires_effective``/``activate_by``,
   * НЕ ``expires_at`` (до активации это потолок, и «истекла 07.11» второго числа
   * читается как ошибка BPMkit). term / expires_at — прежний текст с эффективной
   * датой. Старый MCP без поля — прежний текст по ``expires_at``.
   * Сырая ошибка онлайн-контура (``last_online_error``) — только в ``detail``
   * (под «Подробности»), не в тексте.
   */
  function licenseExpiredView(snapshot) {
    const snap = snapshot || {};
    const licensee = snap.licensee || "BPMkit";
    const cause = typeof snap.expired_cause === "string" ? snap.expired_cause : "";
    const detail = String(snap.last_online_error || "").trim();
    if (cause === "activation_window") {
      const date = formatDate(snap.expires_effective || snap.activate_by || "");
      const why = String(snap.activation_last_error_message_ru || "").trim().replace(/[.\s]+$/, "");
      const until = date ? ` до ${date}` : "";
      return {
        cause,
        date,
        probe: true,
        detail,
        modalTitle: "Лицензия не активирована",
        modalBody:
          `Лицензию ${licensee} не удалось активировать на этом компьютере${until}` +
          (why ? `: ${why}` : "") +
          ". Платные инструменты BPMkit отключены. Обратитесь к издателю за новым " +
          "ключом и проверьте доступ к серверу активации.",
        bannerTitle: "Лицензия не активирована",
        bannerText:
          ` — не удалось активировать на этом компьютере${until}` +
          (why ? `: ${why}` : "") +
          ". Платные инструменты BPMkit отключены — обратитесь к издателю за новым " +
          "ключом и проверьте доступ к серверу активации.",
        stateLabel: "не активирована",
        statusBold: date ? `не активирована до ${date}` : "не активирована",
      };
    }
    const date = formatDate(snap.expires_effective || snap.expires_at);
    return {
      cause,
      date,
      probe: false,
      detail: "",
      modalTitle: "Срок лицензии истёк",
      modalBody:
        `Лицензия ${licensee} закончилась ${date}. ` +
        "Платные инструменты BPMkit отключены, диспетчер продолжает управлять стендами " +
        "в свободной редакции. Продлите лицензию и добавьте новый ключ.",
      bannerTitle: "Срок лицензии истёк",
      bannerText: ` ${date}. Платные инструменты BPMkit отключены — продлите лицензию.`,
      stateLabel: "истекла",
      statusBold: "истекла",
    };
  }

  /** «осталось 2 дня» / «осталось 5 ч.» по ``activation_hours_left``. */
  function activationLeftText(hoursLeft) {
    const hours = Number(hoursLeft);
    if (hoursLeft === null || hoursLeft === undefined || hoursLeft === "" ||
        !Number.isFinite(hours) || hours < 0) return "";
    if (hours < 24) return `${Math.max(1, Math.ceil(hours))} ч.`;
    return pluralDays(Math.ceil(hours / 24));
  }

  /**
   * «BPMkit не может подтвердить лицензию на этом компьютере» — баннер
   * warn/crit по ``activation_notice_level`` (MCP ставит его при pending и хотя бы
   * одной неудачной попытке; crit — последние 24 ч до эффективного срока
   * ``activation_effective_deadline``). ``probe`` — последний результат пробы
   * связи: его класс дописывается к тексту. ``null`` — баннера нет.
   */
  function licenseActivationNoticeView(snapshot, probe) {
    const snap = snapshot || {};
    const level = snap.activation_notice_level;
    if (level !== "warn" && level !== "crit") return null;
    const licensee = snap.licensee || "BPMkit";
    const why = String(snap.activation_last_error_message_ru || "").trim().replace(/[.\s]+$/, "")
      || "сервер активации не ответил";
    const deadline = formatDate(snap.activation_effective_deadline || snap.activation_deadline || "");
    const left = activationLeftText(snap.activation_hours_left);
    let tail = "";
    if (left && deadline) tail = ` Осталось ${left} (до ${deadline}).`;
    else if (left) tail = ` Осталось ${left}.`;
    else if (deadline) tail = ` Срок — до ${deadline}.`;
    let probeLine = "";
    const p = probe && typeof probe === "object" ? probe : null;
    if (p && p.ok) {
      probeLine = " Проверка связи сейчас проходит — нажмите «Повторить активацию».";
    } else if (p && p.message_ru) {
      // Причина уже названа в основной фразе — второй раз её не повторяем (проба и
      // последняя попытка активации нередко приходят с одним и тем же текстом).
      const sameText = (a, b) => {
        const norm = (t) => String(t || "").toLowerCase().replace(/[.\s]+$/, "").replace(/\s+/g, " ").trim();
        const x = norm(a);
        const y = norm(b);
        return !!x && !!y && (x === y || x.indexOf(y) >= 0 || y.indexOf(x) >= 0);
      };
      if (!sameText(why, p.message_ru)) {
        probeLine = ` Проверка связи: ${String(p.message_ru).trim().replace(/[.\s]+$/, "")}.`;
      }
    }
    return {
      level,
      title: "BPMkit не может подтвердить лицензию на этом компьютере",
      text: `: ${why}.${tail}${probeLine}`,
      itText: p && !p.ok ? String(p.it_text_ru || "") : "",
      detail: String(snap.last_online_error || "").trim(),
      modalTitle: "BPMkit не может подтвердить лицензию",
      modalBody:
        `Лицензию ${licensee} пока не удалось активировать на этом компьютере: ${why}.` +
        (left || deadline
          ? ` Осталось ${left || "немного"}${deadline ? ` (до ${deadline})` : ""} — после этого ` +
            "платные инструменты BPMkit отключатся."
          : "") +
        " Проверьте связь с сервером активации и при необходимости передайте текст " +
        "для ИТ-службы.",
    };
  }

  /**
   * Хвост строки состояния, пока активация не подтверждена сервером: warn/crit по
   * ``activation_notice_level`` либо ``activation_state`` pending с неудачной
   * попыткой. При crit — с остатком часов. Пусто — подтверждена/не применимо.
   */
  function licenseUnconfirmedSuffix(snapshot) {
    const snap = snapshot || {};
    const level = snap.activation_notice_level;
    const pendingFailed = snap.activation_state === "pending" &&
      Number(snap.activation_attempts_failed) > 0;
    if (level !== "warn" && level !== "crit" && !pendingFailed) return "";
    if (level === "crit") {
      const left = activationLeftText(snap.activation_hours_left);
      if (left) return ` · лицензия не подтверждена, осталось ${left}`;
    }
    return " · лицензия не подтверждена";
  }

  /** Ключ памяти модалки истёкшей/отозванной лицензии: статус, хвост ID, причина. */
  function licenseCritModalKey(snapshot) {
    const snap = snapshot || {};
    const cause = snap.status === "expired" && snap.expired_cause ? `:${snap.expired_cause}` : "";
    return `${snap.status}:${snap.license_id_tail || ""}${cause}`;
  }

  function setLicenseCritDetails(detail) {
    const box = byId("license-crit-details");
    if (!box) return;
    const text = String(detail || "").trim();
    byId("license-crit-details-text").textContent = text;
    box.hidden = !text;
    box.open = false;
  }

  function setLicenseCritProbe(visible) {
    const btn = byId("license-crit-probe-btn");
    if (btn) btn.hidden = !visible;
  }

  function maybeShowLicenseCritModal(snapshot) {
    const status = snapshot.status;
    if (LICENSE_CRIT_STATUSES.indexOf(status) < 0) {
      maybeShowActivationNoticeModal(snapshot);
      return;
    }
    const key = licenseCritModalKey(snapshot);
    if (licenseCritSeen(key)) return;
    rememberLicenseCrit(key);
    const licensee = snapshot.licensee || "BPMkit";
    if (status === "revoked") {
      byId("license-crit-title").textContent = "Лицензия отозвана";
      byId("license-crit-body").textContent =
        `Издатель отозвал лицензию ${licensee}` +
        (snapshot.license_id_tail ? ` (ID …${snapshot.license_id_tail})` : "") +
        ". Платные инструменты BPMkit отключены, диспетчер продолжает управлять " +
        "стендами в свободной редакции.";
      setLicenseCritDetails("");
      setLicenseCritProbe(false);
    } else {
      const view = licenseExpiredView(snapshot);
      byId("license-crit-title").textContent = view.modalTitle;
      byId("license-crit-body").textContent = view.modalBody;
      setLicenseCritDetails(view.detail);
      setLicenseCritProbe(view.probe);
    }
    byId("license-crit-overlay").hidden = false;
  }

  /**
   * модалка неподтверждённой активации: при каждой загрузке страницы, пока
   * ``activation_notice_level`` непустой; закрытие действует до следующей загрузки.
   */
  function maybeShowActivationNoticeModal(snapshot) {
    const view = licenseActivationNoticeView(snapshot, currentNetProbe());
    if (!view) return;
    if (activationNoticeShownThisLoad) return;
    activationNoticeShownThisLoad = true;
    byId("license-crit-title").textContent = view.modalTitle;
    byId("license-crit-body").textContent = view.modalBody;
    setLicenseCritDetails(view.detail);
    setLicenseCritProbe(true);
    byId("license-crit-overlay").hidden = false;
  }

  /** Кнопки действий активации в баннере: набор из probe / it-text / retry. */
  function setBannerActions(banner, actions) {
    if (!banner) return;
    banner.querySelectorAll("[data-lic-action]").forEach((btn) => {
      btn.hidden = actions.indexOf(btn.dataset.licAction) < 0;
    });
  }

  function renderLicenseBanners(snapshot) {
    const warn = byId("license-banner-warn");
    const crit = byId("license-banner-crit");
    warn.hidden = true;
    crit.hidden = true;
    setBannerActions(warn, []);
    setBannerActions(crit, []);
    const status = snapshot.status;
    const days = Number(snapshot.days_left);
    const date = formatDate(snapshot.expires_at);

    if (status === "expired") {
      const view = licenseExpiredView(snapshot);
      byId("license-banner-crit-title").textContent = view.bannerTitle;
      byId("license-banner-crit-text").textContent = view.bannerText;
      if (view.probe) {
        const probe = currentNetProbe();
        setBannerActions(crit, probe && !probe.ok && probe.it_text_ru ? ["probe", "it-text"] : ["probe"]);
      }
      crit.hidden = false;
      return;
    }
    if (status === "revoked") {
      byId("license-banner-crit-title").textContent = "Лицензия отозвана издателем";
      byId("license-banner-crit-text").textContent = ". Платные инструменты BPMkit отключены.";
      crit.hidden = false;
      return;
    }
    const notice = licenseActivationNoticeView(snapshot, currentNetProbe());
    if (notice) {
      const banner = notice.level === "crit" ? crit : warn;
      const prefix = notice.level === "crit" ? "license-banner-crit" : "license-banner-warn";
      byId(`${prefix}-title`).textContent = notice.title;
      byId(`${prefix}-text`).textContent = notice.text;
      setBannerActions(banner, ["probe", "it-text", "retry"]);
      banner.hidden = false;
      return;
    }
    if (status === "expiring" && Number.isFinite(days) && days >= 4 && days <= 7) {
      byId("license-banner-warn-title").textContent = `Лицензия истекает через ${pluralDays(days)}`;
      byId("license-banner-warn-text").textContent =
        ` — ${date}. Продлите её, чтобы BPMkit не перешёл в свободную редакцию.`;
      warn.hidden = false;
      return;
    }
    if (status === "expiring" && Number.isFinite(days) && days <= 3) {
      byId("license-banner-crit-title").textContent =
        days <= 1 ? "Лицензия истекает завтра" : `Лицензия истекает через ${pluralDays(days)}`;
      byId("license-banner-crit-text").textContent =
        ` — ${date}. После этого платные инструменты BPMkit отключатся.`;
      crit.hidden = false;
    }
  }

  /**
   * Строка состояния про лицензию. Собирается из узлов, а не строкой innerHTML:
   * в неё попадает имя лицензиата и тариф — текст издателя.
   */
  function renderLicenseStatusline(snapshot) {
    const target = byId("sl-license");
    target.textContent = "";
    target.className = "";
    const status = snapshot.status;
    const date = formatDate(snapshot.expires_at);
    const tier = snapshot.tier_label || snapshot.tier || "";
    const days = Number(snapshot.days_left);

    function put(prefix, bold, cls) {
      if (cls) target.className = cls;
      target.appendChild(document.createTextNode(prefix));
      const b = document.createElement("b");
      b.textContent = bold;
      target.appendChild(b);
    }

    const unconfirmed = (status === "valid" || status === "expiring")
      ? licenseUnconfirmedSuffix(snapshot) : "";

    if (status === "valid") {
      put("лицензия ", tier ? `${tier} до ${date}` : `до ${date}`);
    } else if (status === "expiring") {
      const bold = days <= 1 ? "истекает завтра" : `истекает ${date}`;
      put("лицензия ", tier ? `${tier}, ${bold}` : bold, days <= 3 ? "lic-crit" : "lic-warn");
    } else if (status === "expired") {
      put("лицензия ", licenseExpiredView(snapshot).statusBold, "lic-crit");
    } else if (status === "revoked") {
      put("лицензия ", "отозвана", "lic-crit");
    } else if (status === "invalid") {
      put("лицензия ", "не принята", "lic-crit");
    } else if (status === "unavailable") {
      put("лицензия ", "не проверена");
    } else {
      put("лицензия ", "не активирована");
      target.appendChild(document.createTextNode(" · "));
      const link = document.createElement("button");
      link.type = "button";
      link.className = "linklike";
      link.textContent = "добавить";
      link.addEventListener("click", () => openSettings("license"));
      target.appendChild(link);
    }
    if (unconfirmed) target.appendChild(document.createTextNode(unconfirmed));
  }

  /**
   * Строка «Активация» экрана лицензии — честно по ``activation_state``
   * из сводки ``setup license-info --json`` (``licensing.license_summary`` MCP,
   * хаб отдаёт её как есть через ``GET /api/license``).
   *
   * active — «на этом компьютере · дата»; pending — ещё не подтверждена сервером,
   * но в пределах срока (``activation_deadline``, 3 дня с первого запуска), с
   * причиной последней неудачи (``last_online_error``); overdue / cap_exceeded /
   * revoked — красным, с понятным действием. Старый MCP без ``activation_state`` —
   * фолбэк по ``activated``: без прежнего «у издателя» (у клиента это читалось
   * как «издатель не активировал», а значило лишь «онлайн-подтверждения нет»).
   *
   * ``active`` само по себе не значит «сервер подтвердил»: при продлении активация
   * перенесена с прежнего ключа. Поэтому идущая фоновая попытка (``activation_job``)
   * показывается всегда, а её неудача — отдельной фразой, пока MCP не сообщит о более
   * поздней удачной. Лицензия без онлайн-активации (``activation_exempt``) — как есть.
   * Возвращает ``{key, text, cls, unconfirmed}``: подпись поля, значение, класс цвета и
   * «активация действует, но сервер её в последней попытке не подтвердил».
   */
  function licenseActivationView(snapshot) {
    const snap = snapshot || {};
    // фраза для человека из словаря причин MCP
    // (``activation_last_error_message_ru``); сырой ``last_online_error`` при ней
    // уходит под «Подробности» (renderLicensePane). Старый MCP без фразы — как было.
    const friendly = String(snap.activation_last_error_message_ru || "").trim();
    const err = friendly || String(snap.last_online_error || "").trim();
    const withErr = (text) => (err ? `${text}. Последняя ошибка: ${err}` : text);
    const deadline = snap.activation_deadline ? formatDate(snap.activation_deadline) : "";
    const here = () => [
      snap.fingerprint_label ? `этом компьютере (${snap.fingerprint_label})` : "этом компьютере",
      snap.activated_at ? formatDate(snap.activated_at) : "",
    ].filter(Boolean).join(" · ");

    const job = snap.activation_job || null;
    if (job && job.state === "running" && !snap.activation_exempt) {
      return { key: "Активация", text: "проверяется сервером активации…", cls: "lic-warn" };
    }
    const confirmedLater = !!job && Number(snap.activation_attempts_failed) === 0 &&
      Date.parse(snap.activation_last_attempt_at) >= Date.parse(job.started_at);
    const unconfirmed = !!job && job.ok === false && !snap.activation_exempt && !confirmedLater;
    switch (snap.activation_state) {
      case "active":
        if (unconfirmed) {
          const why = friendly || String(job.error || "").trim() || err;
          return {
            key: "Активация",
            text: "действует, но сервер активации её пока не подтвердил" +
              (why ? `. Последняя ошибка: ${why}` : ""),
            cls: "lic-warn",
            unconfirmed: true,
          };
        }
        return { key: "Активирована на", text: here(), cls: "" };
      case "pending":
        return {
          key: "Активация",
          text: withErr(`ожидает подтверждения сервером${deadline ? ` (до ${deadline})` : ""}`),
          cls: "lic-warn",
        };
      case "overdue":
        return {
          key: "Активация",
          text: withErr(
            `срок подтверждения истёк${deadline ? ` ${deadline}` : ""} — платные инструменты ` +
            "отключены. Подключитесь к интернету, чтобы подтвердить активацию"),
          cls: "lic-crit",
        };
      case "cap_exceeded":
        return {
          key: "Активация",
          text: "превышено число установок — освободите установку на другом компьютере " +
            "или обратитесь к издателю",
          cls: "lic-crit",
        };
      case "revoked":
        return {
          key: "Активация",
          text: "установка отозвана издателем — обратитесь к издателю",
          cls: "lic-crit",
        };
      default:
        break;
    }
    // Старый MCP (нет activation_state) или незнакомое значение — по activated.
    if (snap.activated) return { key: "Активирована на", text: here(), cls: "" };
    return { key: "Активация", text: withErr("онлайн-активация не подтверждена"), cls: "lic-warn" };
  }

  // Форма ключа поверх действующей лицензии («Заменить или продлить…»). Удалять
  // прежнюю лицензию ради нового ключа не нужно: CLI проверяет новый ключ ДО
  // записи, невалидный прежний не трогает, продление сохраняет активацию.
  let licenseReplaceOpen = false;
  // Лицензия есть, но ключ не годится (истёк/отозван/не прошёл проверку) — форма
  // нового ключа открыта сразу, без лишнего нажатия.
  // Все статусы «ключ есть, но не действует» — те же, по которым MCP пересобирает
  // вердикт при замене ключа (licensing._RECHECK_KEYED_STATUSES).
  const LICENSE_NEEDS_KEY_STATUSES = ["expired", "revoked", "invalid", "not_yet_valid",
    "device_mismatch"];

  function renderLicenseForm(snapshot) {
    const status = snapshot.status;
    const unknown = LICENSE_UNKNOWN_STATUSES.indexOf(status) >= 0;
    const needsKey = !unknown && LICENSE_NEEDS_KEY_STATUSES.indexOf(status) >= 0;
    const replacing = !unknown && !needsKey && licenseReplaceOpen;
    const form = byId("license-form");
    if (form) form.hidden = !(unknown || needsKey || replacing);
    const replaceBtn = byId("lic-replace-btn");
    if (replaceBtn) replaceBtn.hidden = unknown || needsKey || replacing;
    const cancelBtn = byId("license-form-cancel-btn");
    if (cancelBtn) cancelBtn.hidden = !replacing;
    const title = byId("license-form-title");
    const lead = byId("license-form-lead");
    const btn = byId("license-activate-btn");
    if (unknown) {
      if (title) title.textContent = "Добавить лицензию";
      if (lead) lead.innerHTML = "Вставьте ключ или укажите файл <code>.lic</code> — " +
        "диспетчер проверит и активирует его сам.";
      if (btn) btn.textContent = "Активировать";
    } else {
      if (title) title.textContent = needsKey ? "Новый ключ лицензии" : "Заменить или продлить лицензию";
      if (lead) lead.innerHTML = "Вставьте новый ключ или укажите файл <code>.lic</code> — " +
        "прежний удалять не нужно. Новый ключ проверяется до записи: если он не подойдёт, " +
        "останется действующий. Продление той же лицензии сохраняет активацию.";
      if (btn) btn.textContent = "Сохранить ключ";
    }
  }

  function renderLicensePane(snapshot) {
    const status = snapshot.status;
    const unknown = LICENSE_UNKNOWN_STATUSES.indexOf(status) >= 0;
    byId("license-active").hidden = unknown;
    byId("license-free").hidden = !unknown;
    renderLicenseForm(snapshot);

    const freeTitle = byId("license-free-title");
    if (freeTitle) {
      freeTitle.textContent = snapshot.check_failed
        ? "Не удалось проверить лицензию — её состояние сейчас неизвестно."
        : "Лицензия не активирована — работает свободная редакция.";
    }

    const unavailable = byId("license-unavailable");
    if (snapshot.check_failed) {
      // Отказ/таймаут CLI — это «не удалось проверить», а не «лицензии нет».
      const why = String(snapshot.check_error || snapshot.detail || "CLI BPMkit не ответил").trim()
        .replace(/[.\s]+$/, "");
      const when = snapshot.stale && snapshot.checked_at ? formatDate(snapshot.checked_at) : "";
      unavailable.hidden = false;
      unavailable.textContent = snapshot.stale
        ? `Не удалось обновить сведения о лицензии (${why}). Показаны данные последней ` +
          `успешной проверки${when ? ` от ${when}` : ""}; проверка повторится автоматически.`
        : `Не удалось проверить лицензию: ${why}. Это не значит, что лицензии нет: ` +
          "проверка повторится автоматически. Если сообщение не пропадает — укажите путь " +
          "к CLI в «Настройки → Основные».";
    } else if (status === "unavailable") {
      unavailable.hidden = false;
      unavailable.textContent =
        `Проверить лицензию не удалось: ${snapshot.detail || "CLI BPMkit недоступен"}. ` +
        "Укажите путь к CLI в «Настройки → Основные».";
    } else {
      unavailable.hidden = true;
    }
    const checking = byId("license-checking");
    if (checking) {
      const since = snapshot.checked_at ? ` от ${formatDate(snapshot.checked_at)}` : "";
      checking.hidden = !snapshot.checking;
      checking.textContent = `Проверяем лицензию… Показаны данные последней проверки${since}.`;
    }
    if (unknown) return;

    byId("lic-licensee").textContent = snapshot.licensee || "—";
    byId("lic-tier").textContent = snapshot.tier_label || snapshot.tier || "—";

    const [label, cls] = LICENSE_STATE_LABELS[status] || [status || "—", ""];
    const stateEl = byId("lic-state");
    const days = Number(snapshot.days_left);
    stateEl.textContent =
      status === "expiring" && Number.isFinite(days)
        ? (days <= 1 ? "истекает завтра" : `истекает через ${pluralDays(days)}`)
        : label;
    stateEl.className = `lic-v ${cls}`;

    let until = snapshot.expires_at ? formatDate(snapshot.expires_at) : "бессрочно";
    if (status === "expired") {
      // эффективная дата истечения; для непройденного окна активации —
      // activate_by (до активации expires_at — лишь потолок срока).
      const expired = licenseExpiredView(snapshot);
      stateEl.textContent = expired.stateLabel;
      if (expired.date) until = expired.date;
    }
    byId("lic-until").textContent = until;
    const activation = licenseActivationView(snapshot);
    const activatedEl = byId("lic-activated");
    activatedEl.textContent = activation.text;
    activatedEl.className = `lic-v ${activation.cls}`.trim();
    const activatedKey = byId("lic-activated-k");
    if (activatedKey) activatedKey.textContent = activation.key;
    byId("lic-source").textContent =
      LICENSE_SOURCE_LABELS[snapshot.source] || snapshot.source || "—";
    const standLock = licenseStandLockView(snapshot);
    const standRow = byId("lic-mcp-stand-row");
    if (standRow) {
      standRow.hidden = !standLock.visible;
      const standEl = byId("lic-mcp-stand");
      standEl.textContent = standLock.text || "—";
      standEl.title = standLock.title;
    }

    // Сырая ошибка — только свёрнутой, и только когда рядом уже есть фраза для
    // человека (у старого MCP фразы нет, и сырой текст стоит в строке «Активация»).
    const raw = String(snapshot.last_online_error || "").trim();
    const friendly = String(snapshot.activation_last_error_message_ru || "").trim();
    const details = byId("lic-details");
    if (details) {
      const showRaw = !!raw && !!friendly && snapshot.activation_state !== "active";
      byId("lic-details-text").textContent = showRaw ? raw : "";
      details.hidden = !showRaw;
    }
  }

  // --- связь с сервером активации и повтор активации ---
  //
  // Проба — ``POST /api/license/net-probe`` → ``setup net-probe --json`` у CLI MCP:
  // тот же выбор прокси, что у онлайн-контура лицензирования, ключ не уходит.
  // Последний результат хранит и процесс хаба (``net_probe_last`` в снимке
  // лицензии) — баннер видит его и после перезагрузки вкладки.

  let lastNetProbe = null;
  let netProbeInFlight = null;

  /** Самый свежий из результатов пробы: этой вкладки или процесса хаба. */
  function currentNetProbe() {
    const fromHub = lastLicense && lastLicense.net_probe_last;
    if (!lastNetProbe) return fromHub || null;
    if (!fromHub) return lastNetProbe;
    return String(fromHub.checked_at || "") > String(lastNetProbe.checked_at || "")
      ? fromHub : lastNetProbe;
  }

  /**
   * Текст результата пробы для окна «Лицензия»: ``{text, cls, itText, detail}``.
   * Класс причины — ``message_ru`` от MCP; сырая ошибка — только в ``detail``.
   */
  function netProbeView(probe) {
    const p = probe || {};
    const where = p.host ? `${p.host}${p.port && Number(p.port) !== 443 ? `:${p.port}` : ""}` : "";
    const proxy = p.proxy && p.proxy !== "direct" ? `через прокси ${p.proxy}` : "напрямую";
    if (p.ok) {
      return {
        text: `Связь есть: сервер активации${where ? ` ${where}` : ""} отвечает (${proxy}` +
          `${Number.isFinite(Number(p.elapsed_ms)) ? `, ${Number(p.elapsed_ms)} мс` : ""}).`,
        cls: "pane-note pane-note-ok",
        itText: "",
        detail: "",
      };
    }
    const why = String(p.message_ru || "").trim().replace(/[.\s]+$/, "")
      || "проверка не прошла";
    const meta = [p.stage ? `этап: ${p.stage}` : "", p.cause ? `причина: ${p.cause}` : "",
      `подключение ${proxy}`].filter(Boolean).join("; ");
    const raw = String(p.detail || "").trim();
    return {
      text: `Нет связи с сервером активации${where ? ` ${where}` : ""}: ${why}.`,
      cls: "pane-note pane-note-warn",
      itText: String(p.it_text_ru || ""),
      detail: [meta, raw].filter(Boolean).join("\n"),
    };
  }

  function renderNetProbe() {
    const probe = currentNetProbe();
    const result = byId("license-probe-result");
    const copyBtn = byId("license-it-copy-btn");
    const details = byId("license-probe-details");
    if (!result) return;
    if (!probe) {
      result.hidden = true;
      if (copyBtn) copyBtn.hidden = true;
      if (details) details.hidden = true;
      return;
    }
    const view = netProbeView(probe);
    result.className = view.cls;
    result.textContent = view.text;
    result.hidden = false;
    if (copyBtn) copyBtn.hidden = !view.itText;
    if (details) {
      byId("license-probe-details-text").textContent = view.detail;
      details.hidden = !view.detail;
    }
  }

  function showNetProbeError(message) {
    const result = byId("license-probe-result");
    if (!result) return;
    result.className = "pane-note pane-note-warn";
    result.textContent = `Проверить связь не удалось: ${message}`;
    result.hidden = false;
  }

  /** Проба связи. ``quiet`` — автозапуск: ошибку не показываем тостом. */
  async function runNetProbe(btn, { quiet = false } = {}) {
    if (netProbeInFlight) return netProbeInFlight;
    if (btn) setButtonBusy(btn, "Проверяем связь…");
    netProbeInFlight = (async () => {
      try {
        const data = await apiSend("POST", "/api/license/net-probe");
        lastNetProbe = data && data.probe ? data.probe : null;
        return lastNetProbe;
      } catch (e) {
        if (!quiet) {
          const message = licenseErrorText(e);
          showNetProbeError(message);
          toast(`Проверить связь не удалось: ${message}`);
        }
        return null;
      } finally {
        if (btn) clearButtonBusy(btn);
      }
    })();
    let probe = null;
    try {
      probe = await netProbeInFlight;
    } finally {
      netProbeInFlight = null;
    }
    renderNetProbe();
    if (lastLicense) renderLicenseBanners(lastLicense);
    if (probe && !quiet) toast(netProbeView(probe).text);
    return probe;
  }

  /** «Текст для ИТ»: из последней пробы, а нет её — сначала проба. */
  async function copyItText(btn) {
    let probe = currentNetProbe();
    if (!probe || probe.ok) probe = await runNetProbe(btn, { quiet: true });
    if (!probe) {
      toast("Проверить связь не удалось — текст для ИТ не готов.");
      return;
    }
    if (probe.ok) {
      toast("Связь с сервером активации есть — ИТ-службе писать не нужно.");
      return;
    }
    const text = String(probe.it_text_ru || "").trim();
    if (!text) {
      toast("Для этой причины готового текста для ИТ нет — пришлите издателю диагностику.");
      return;
    }
    await copyText(text, "Скопирован текст для ИТ-службы. Вставьте его в письмо или заявку " +
      "в вашу ИТ-службу.");
  }

  /** «Повторить активацию»: фоновая попытка мимо часового интервала MCP. Кнопка не
   *  держит человека, пока MCP ждёт сервер (повторы на сетевом отказе — до ~1,5 мин):
   *  ответ хаба сразу, строка «Активация» — «проверяется сервером активации…», статус
   *  опрашивается тем же механизмом, что после записи ключа, итог — тостом. Повторное
   *  нажатие, пока попытка идёт, новую не запускает. */
  let licenseRetryPending = false;

  async function retryActivation(btn) {
    const running = lastLicense && lastLicense.activation_job &&
      lastLicense.activation_job.state === "running";
    if (licenseRetryPending || running) {
      toast("Активация уже проверяется — дождитесь результата.");
      return;
    }
    licenseRetryPending = true;
    if (btn) setButtonBusy(btn, "Запускаем…");
    let data = null;
    try {
      data = await apiSend("POST", "/api/license/refresh", { background: true });
    } catch (e) {
      licenseRetryPending = false;
      toast(`Повторить активацию не удалось: ${licenseErrorText(e)}`);
      return;
    } finally {
      if (btn) clearButtonBusy(btn);
    }
    licenseRetryNotify = true;
    licenseRetryPending = false;
    applyLicenseMutation(data);
    if (!(data && data.activation_job && data.activation_job.state === "running")) {
      finishLicenseRetry(data);
    }
  }

  // Итог фоновой попытки «Повторить активацию» — тостом, один раз.
  let licenseRetryNotify = false;

  function finishLicenseRetry(fresh) {
    if (!licenseRetryNotify) return;
    licenseRetryNotify = false;
    const job = (fresh && fresh.activation_job) || {};
    if (job.ok === true) {
      toast("Активация подтверждена сервером.");
      return;
    }
    const why = String((fresh && fresh.activation_last_error_message_ru) || job.error || "").trim();
    toast(why ? `Активация не подтверждена: ${why}` : "Активация пока не подтверждена сервером.");
    // после неудачной активации — проба, её класс уйдёт в баннер.
    runNetProbe(null, { quiet: true });
  }

  function licenseProbeDone(key) {
    try {
      return sessionStorage.getItem(LICENSE_PROBE_DONE_KEY) === key;
    } catch (e) {
      return false;
    }
  }

  function rememberLicenseProbe(key) {
    try {
      sessionStorage.setItem(LICENSE_PROBE_DONE_KEY, key);
    } catch (e) {
      /* см. licenseCritSeen */
    }
  }

  /**
   * автозапуск пробы после неудачной активации — один раз на
   * попытку (``activation_last_attempt_at``) и только если у хаба нет пробы
   * свежее этой попытки (другая вкладка уже проверила).
   */
  function maybeAutoNetProbe(snapshot) {
    const snap = snapshot || {};
    if (snap.edition !== "companion") return;
    const failed = Number(snap.activation_attempts_failed) > 0;
    const relevant = !!snap.activation_notice_level ||
      (snap.status === "expired" && snap.expired_cause === "activation_window");
    if (!failed || !relevant) return;
    const attempt = String(snap.activation_last_attempt_at || "");
    const hubProbe = snap.net_probe_last;
    if (hubProbe && attempt && String(hubProbe.checked_at || "") >= attempt) return;
    const key = `${snap.license_id_tail || ""}:${attempt}`;
    if (licenseProbeDone(key)) return;
    rememberLicenseProbe(key);
    runNetProbe(null, { quiet: true });
  }

  function renderLicenseNet(snapshot) {
    const box = byId("license-net");
    if (!box) return;
    box.hidden = snapshot.edition !== "companion";
    const retry = byId("license-retry-btn");
    if (retry) {
      const st = snapshot.activation_state;
      retry.hidden = !(LICENSE_CHANNEL_STATUSES.indexOf(snapshot.status) >= 0 &&
        (st === "pending" || st === "overdue" || !!snapshot.activation_notice_level ||
          !!licenseActivationView(snapshot).unconfirmed));
    }
    renderNetProbe();
  }

  // --- архив диагностики ---
  //
  // ``POST /api/diag/bundle`` → ``setup diag-bundle --json``: архив на рабочий
  // стол, по сети ничего не уходит. «Открыть папку» — ``POST /api/diag/open-folder``
  // без пути в теле: хаб открывает папку архива, который собрал сам.

  async function runDiagBundle(btn) {
    const status = byId("about-diag-status");
    const openBtn = byId("about-diag-open-btn");
    if (btn) setButtonBusy(btn, "Собираем архив…");
    if (status) {
      status.className = "pane-note";
      status.textContent = "Собираем логи и состояние BPMkit — это может занять до пары минут…";
      status.hidden = false;
    }
    try {
      const data = await apiSend("POST", "/api/diag/bundle");
      if (status) {
        status.className = "pane-note pane-note-ok";
        status.textContent =
          `Архив диагностики сохранён: ${data.path}. Пришлите этот файл издателю ` +
          "(info@bpmkit.pro) — секреты и имя пользователя в нём замаскированы." +
          (data.fallback_reason ? ` Рабочий стол недоступен (${data.fallback_reason}).` : "");
      }
      if (openBtn) openBtn.hidden = false;
      toast("Архив диагностики сохранён");
    } catch (e) {
      if (status) {
        status.className = "pane-note pane-note-warn";
        status.textContent = `Архив диагностики не собран: ${licenseErrorText(e)}`;
      }
      if (openBtn) openBtn.hidden = true;
    } finally {
      if (btn) clearButtonBusy(btn);
    }
  }

  async function openDiagFolder() {
    try {
      await apiSend("POST", "/api/diag/open-folder");
    } catch (e) {
      toast(`Не удалось открыть папку: ${licenseErrorText(e)}`);
    }
  }

  function setupDiagBundle() {
    const btn = byId("about-diag-btn");
    if (btn) btn.addEventListener("click", () => runDiagBundle(btn));
    const openBtn = byId("about-diag-open-btn");
    if (openBtn) openBtn.addEventListener("click", openDiagFolder);
    const menuItem = byId("help-menu-diag");
    if (menuItem) {
      menuItem.addEventListener("click", () => {
        openSettings("about");
        runDiagBundle(byId("about-diag-btn"));
      });
    }
  }

  // «Сейчас используется: <команда>» / «Сейчас: CLI не найден» под полем «CLI
  // BPMkit» (Настройки → Основные). ``cli`` — итоговая команда строкой
  // (subprocess.list2cmdline на хабе) или null, если резолв ничего не нашёл.
  function renderCliHint(snapshot) {
    const hint = byId("cli-current-hint");
    if (!hint) return;
    hint.textContent = snapshot && snapshot.cli
      ? `Сейчас используется: ${snapshot.cli}`
      : "Сейчас: CLI не найден";
  }

  // «Обновления: подключены / не подключены — нет лицензии».
  //
  // Источников два, и они приходят В РАЗНОЕ ВРЕМЯ: /api/version знает редакцию
  // сборки, /api/license — состояние лицензии. Поэтому функция зовётся из
  // обоих мест и каждый раз берёт то, что уже известно: иначе более поздний
  // ответ затирал бы более точный текст более общим.
  let lastEdition = null;

  function renderAboutUpdates(edition) {
    if (edition !== undefined && edition !== null) lastEdition = edition;
    const el = byId("about-edition");
    const link = byId("about-license-link");
    if (!el) return;

    if (lastEdition === null) {
      el.textContent = "—";
      if (link) link.hidden = true;
      return;
    }
    if (lastEdition !== "companion") {
      // Сборка без канала обновлений: лицензия тут ни при чём, и ссылка на
      // неё была бы ложным следом.
      el.textContent = "не подключены — сборка без канала обновлений";
      if (link) link.hidden = true;
      return;
    }
    const lic = lastLicense || {};
    const connected =
      LICENSE_CHANNEL_STATUSES.indexOf(lic.status) >= 0;
    el.textContent = connected
      ? "подключены"
      : licenseUnknownText()
      ? licenseUnknownText().toLowerCase()
      : lic.status
      ? `не подключены — лицензия ${(LICENSE_STATE_LABELS[lic.status] || [lic.status])[0]}`
      : "не подключены — нет лицензии";
    if (link) link.hidden = connected;
  }

  // Единственный источник правды для фактической версии MCP — читают и экран
  // лицензии (renderMcpRow не звонит до первого ответа канала обновлений, а
  // /api/license отвечает и в свободной редакции), и статус канала. Приоритет
  //: (а) license.mcp_version — CLI сказал явно; (б)
  // current_version канала обновлений (тот же MCP, но по данным канала); (в)
  // иначе честно «неизвестна», с уточнением, если известно, что CLI вовсе не
  // найден (снимок лицензии cli === null).
  function renderMcpVersion() {
    const lic = lastLicense || {};
    const rel = releasesBlock(lastCompanionStatus);
    const version = String(lic.mcp_version || rel.current_version || "").trim();

    syncWhatsNewButtons();
    const mcpVersionEl = byId("about-mcp-version");
    if (mcpVersionEl) {
      mcpVersionEl.textContent = version
        || (lic.cli === null ? "неизвестна — не найден CLI BPMkit" : "неизвестна");
    }

    // Строка состояния внизу: сегмент не прячем даже без версии — «MCP
    // неизвестна» видно всегда, а подсказка (title) ведёт чинить это в
    // «Настройки → Основные», поле «CLI BPMkit».
    const slMcp = byId("sl-mcp");
    const slMcpVersion = byId("sl-mcp-version");
    if (slMcp && slMcpVersion) {
      slMcp.hidden = false;
      if (version) {
        slMcpVersion.textContent = version;
        slMcp.removeAttribute("title");
      } else {
        slMcpVersion.textContent = "неизвестна";
        slMcp.title = "Версия MCP неизвестна — укажите CLI BPMkit в «Настройки → Основные»";
      }
    }
  }

  function applyLicense(snapshot) {
    // Проверку не удалось выполнить, а прежний снимок показывал действующую
    // лицензию: окно «Обновления» и кнопки канала остаются в рабочем виде (лицензия
    // «не проверена» ≠ «лицензии нет»); плашка с причиной — из check_failed.
    if (snapshot && snapshot.check_failed && snapshot.status === "unavailable" &&
        lastLicense && lastLicense.edition === "companion" &&
        LICENSE_CHANNEL_STATUSES.indexOf(lastLicense.status) >= 0) {
      snapshot = Object.assign({}, lastLicense, {
        check_failed: true,
        stale: true,
        check_error: snapshot.check_error || snapshot.detail || "",
      });
    }
    lastLicense = snapshot;
    // «Есть лицензия» = действующая (в т.ч. истекающая). Истёкшая/отозванная —
    // тоже «нет лицензии» для канала издателя: бэкенд её не примет.
    const known = snapshot.edition === "companion"
      && LICENSE_CHANNEL_STATUSES.indexOf(snapshot.status) >= 0;
    // Кнопка «Обновления» и одноимённый раздел настроек существуют только там,
    // где им есть что делать: без лицензии канал издателя не работает вовсе.
    // кнопка «Обновления» видна всегда (платная и свободная редакция
    // показывают разное содержимое окна — см. applyUpdatesEditionView); только
    // раздел настроек «Обновления» остаётся привязан к лицензии.
    byId("rail-updates").hidden = !known;
    if (updatesDialogIsOpen()) applyUpdatesEditionView();
    if (!known && document.querySelector('.settings-pane[data-pane="updates"].active')) {
      selectSettingsPane("general");
    }
    renderLicensePane(snapshot);
    renderLicenseNet(snapshot);
    renderLicenseBanners(snapshot);
    renderLicenseStatusline(snapshot);
    renderCliHint(snapshot);
    renderMcpVersion();
    renderAboutUpdates();
    renderMcpChip();
    if (document.querySelector('.settings-pane[data-pane="mcp"].active')) renderMcpPane();
    maybeShowLicenseCritModal(snapshot);
    maybeAutoNetProbe(snapshot);
  }

  // Повтор проверки лицензии, пока CLI не отвечает: возврат в рабочий вид — сам,
  // без перезапуска диспетчера и без нажатий. Один отложенный вызов за раз.
  const LICENSE_RECHECK_MS = 30000;
  // Пока диспетчер проверяет лицензию в фоне, итог забирается частым опросом.
  const LICENSE_CHECKING_POLL_MS = 2000;
  let licenseRecheckTimer = null;

  /** Ключ сменили, новой сводки ещё нет: прежние данные убираются, экран -- «проверяем». */
  function renderLicenseChecking() {
    lastLicense = null;
    ["license-active", "license-free", "license-unavailable"].forEach((id) => {
      byId(id).hidden = true;
    });
    byId("license-checking").hidden = false;
    byId("license-checking").textContent = "Проверяем лицензию…";
    byId("sl-license").className = "";
    byId("sl-license").textContent = "лицензия проверяется…";
    renderLicenseBanners({});
    if (updatesDialogIsOpen()) applyUpdatesEditionView();
    renderAboutUpdates();
    renderMcpPane();
  }

  /** Сводка с хаба на экран; пока она не окончательная -- следующий опрос. */
  function takeLicense(data) {
    clearTimeout(licenseRecheckTimer);
    licenseRecheckTimer = null;
    if (!data) return;
    // Сводка пришла -- текст сбоя опроса снимается. `pollError` ставит только сбой опроса:
    // ошибки ввода ключа и чтения файла с ним не совпадают и остаются.
    const errorEl = byId("license-error");
    if (errorEl.pollError && errorEl.textContent === errorEl.pollError) errorEl.textContent = "";
    errorEl.pollError = "";
    // «checking» без прежней сводки применять нечего: экран остаётся в виде «проверяем».
    // Прежняя сводка относится к прежнему ключу: отказ проверки её на экране не держит.
    if (data.key_changed) lastLicense = null;
    if (data.status !== "checking") applyLicense(data);
    else if (data.key_changed) renderLicenseChecking();
    if (data.checking) {
      licenseRecheckTimer = setTimeout(refreshLicense, LICENSE_CHECKING_POLL_MS);
    } else if (data.check_failed) {
      licenseRecheckTimer = setTimeout(refreshLicense, LICENSE_RECHECK_MS);
    }
  }

  async function refreshLicense() {
    clearTimeout(licenseRecheckTimer);
    licenseRecheckTimer = null;
    try {
      takeLicense(await apiGet("/api/license"));
    } catch (e) {
      const errorEl = byId("license-error");
      if (!errorEl.textContent || errorEl.textContent === errorEl.pollError) {
        errorEl.textContent = errorEl.pollError = describeApiError(e);
      }
      licenseRecheckTimer = setTimeout(refreshLicense, LICENSE_RECHECK_MS);
    }
  }

  /** Ответ мутации лицензии имеет ту же форму, что GET, — применяем как снимок. */
  function applyLicenseMutation(data) {
    takeLicense(data);
    refreshCompanionStatus({ quiet: true });
    pollLicenseActivation(data);
  }

  // Активация после записи ключа идёт фоном на хабе: опрашиваем сводку, пока
  // ``activation_job.state === "running"`` (не дольше LICENSE_ACT_POLL_MAX_MS).
  const LICENSE_ACT_POLL_MS = 4000;
  const LICENSE_ACT_POLL_MAX_MS = 200000;
  let licenseActPollTimer = null;
  let licenseActPollStarted = 0;

  function pollLicenseActivation(data) {
    const job = data && data.activation_job;
    if (!job || job.state !== "running") return;
    if (!licenseActPollStarted) licenseActPollStarted = Date.now();
    if (licenseActPollTimer) clearTimeout(licenseActPollTimer);
    licenseActPollTimer = setTimeout(async () => {
      licenseActPollTimer = null;
      if (Date.now() - licenseActPollStarted > LICENSE_ACT_POLL_MAX_MS) {
        licenseActPollStarted = 0;
        return;
      }
      try {
        const fresh = await apiGet("/api/license");
        takeLicense(fresh);
        const freshJob = fresh && fresh.activation_job;
        if (fresh && (fresh.checking || (freshJob && freshJob.state === "running"))) {
          pollLicenseActivation({ activation_job: { state: "running" } });
        } else {
          licenseActPollStarted = 0;
          if (licenseRetryNotify) {
            finishLicenseRetry(fresh);
          } else if (freshJob && freshJob.ok === true) {
            toast("Активация подтверждена сервером");
          }
        }
      } catch (e) {
        pollLicenseActivation(data);
      }
    }, LICENSE_ACT_POLL_MS);
  }

  /** Текст тоста после записи ключа: что стало с прежним и с активацией. */
  function licenseStoredToast(data) {
    const replaced = (data && data.replaced) || {};
    const online = (data && data.online_activation) || {};
    let text;
    if (replaced.kind === "renewal_same_id" || (replaced.kind === "renewal_customer" && replaced.activation_kept)) {
      text = "Лицензия продлена, активация сохранена";
    } else if (replaced.previous_license_id) {
      text = "Лицензия заменена";
    } else {
      text = "Ключ сохранён";
    }
    const shadow = (data && data.shadow) || {};
    if (shadow.warning) text += `. Внимание: ${shadow.warning}`;
    if (online.skipped && data.activation_state !== "active") {
      text += ". Активация выполняется в фоне — статус обновится сам";
    } else if (online.skipped && !data.activation_exempt) {
      text += ". Сервер активации проверяет ключ в фоне — статус обновится сам";
    } else if (online.ok === false && data.activation_state !== "active") {
      text += ". Сервер активации пока не подтвердил установку — попытки продолжатся";
    }
    return text;
  }

  function closeLicenseReplaceForm() {
    licenseReplaceOpen = false;
    byId("license-token").value = "";
    if (lastLicense) renderLicenseForm(lastLicense);
  }

  function licenseErrorText(e) {
    const payload = e && e.data;
    if (payload && (payload.error || payload.detail)) {
      return [payload.error, payload.detail].filter(Boolean).join(": ");
    }
    return describeApiError(e);
  }

  async function activateLicenseToken() {
    const btn = byId("license-activate-btn");
    const statusEl = byId("license-free-status");
    const errorEl = byId("license-error");
    const token = byId("license-token").value.trim();
    errorEl.textContent = "";
    statusEl.textContent = "";
    if (!token) {
      errorEl.textContent = "Вставьте текст ключа или укажите файл лицензии.";
      return;
    }
    setButtonBusy(btn, "Сохраняем…");
    try {
      const data = await apiSend("PUT", "/api/license", { token });
      byId("license-token").value = "";
      licenseReplaceOpen = false;
      applyLicenseMutation(data);
      toast(licenseStoredToast(data));
    } catch (e) {
      errorEl.textContent = licenseErrorText(e);
      await refreshLicenseAfterStoreError(e);
    } finally {
      clearButtonBusy(btn);
    }
  }

  /** Отказ записи ключа с НЕЯСНЫМ исходом (таймаут CLI, хаб не ответил, 5xx): ключ мог
   *  успеть сохраниться — экран перечитывает сводку и показывает фактическое состояние.
   *  Обычный отказ проверки ключа (CLI ответил «не принят») исход знает — без приписки. */
  async function refreshLicenseAfterStoreError(e) {
    const unclear = !e || !e.status || e.status >= 500 || !!(e.data && e.data.transient);
    if (!unclear) return;
    try {
      let fresh = await apiGet("/api/license");
      takeLicense(fresh);
      while (fresh && fresh.checking) {
        await new Promise((resolve) => setTimeout(resolve, LICENSE_CHECKING_POLL_MS));
        fresh = await apiGet("/api/license");
        takeLicense(fresh);
      }
      const known = LICENSE_UNKNOWN_STATUSES.indexOf(fresh && fresh.status) < 0;
      if (known && fresh.licensee) {
        byId("license-error").textContent += ` Сейчас на экране — фактическое состояние ` +
          `лицензии (${fresh.licensee}).`;
      }
    } catch (e) {
      // сводка тоже недоступна — остаётся текст исходной ошибки
    }
  }

  /** Ключ из файла: на хаб уходит ПУТЬ, содержимое через страницу не едет. */
  async function activateLicenseFile(path) {
    const errorEl = byId("license-error");
    errorEl.textContent = "";
    try {
      const data = await apiSend("POST", "/api/license/file", { path });
      licenseReplaceOpen = false;
      applyLicenseMutation(data);
      toast(licenseStoredToast(data));
    } catch (e) {
      errorEl.textContent = licenseErrorText(e);
      await refreshLicenseAfterStoreError(e);
    }
  }

  async function deleteLicense() {
    const confirmed = await styledConfirm(
      "Удалить лицензию",
      "Снять активацию с этого компьютера и удалить ключ? Ключ можно будет использовать на другой машине."
    );
    if (!confirmed) return;
    const btn = byId("lic-delete-btn");
    const errorEl = byId("license-error");
    errorEl.textContent = "";
    setButtonBusy(btn, "Удаляем…");
    try {
      const data = await apiSend("DELETE", "/api/license");
      applyLicenseMutation(data);
      // remote: released | unreachable | error — исход у издателя, локальное
      // удаление выполняется в любом случае, и умалчивать о разнице нельзя.
      toast(data && data.remote === "released"
        ? "Лицензия удалена, активация снята у издателя"
        : "Лицензия удалена локально; активация у издателя не снята");
    } catch (e) {
      errorEl.textContent = licenseErrorText(e);
    } finally {
      clearButtonBusy(btn);
    }
  }

  function setupLicensePane() {
    byId("license-activate-btn").addEventListener("click", activateLicenseToken);
    byId("lic-delete-btn").addEventListener("click", deleteLicense);
    byId("lic-replace-btn").addEventListener("click", () => {
      licenseReplaceOpen = true;
      byId("license-error").textContent = "";
      if (lastLicense) renderLicenseForm(lastLicense);
      byId("license-token").focus();
    });
    byId("license-form-cancel-btn").addEventListener("click", closeLicenseReplaceForm);
    byId("license-pick-btn").addEventListener("click", async () => {
      const path = await pickPath({
        kind: "file",
        title: "Файл лицензии BPMkit",
        filter: "Лицензия (*.lic)|*.lic|Все файлы (*.*)|*.*",
      });
      if (path) await activateLicenseFile(path);
    });

    // Перетаскивание файла: содержимое читается в браузере и уезжает тем же
    // PUT, что и вставленный текст — путь у dropped-файла недоступен в принципе.
    const drop = byId("license-drop");
    ["dragenter", "dragover"].forEach((type) => {
      drop.addEventListener(type, (evt) => {
        evt.preventDefault();
        drop.classList.add("license-drop-over");
      });
    });
    ["dragleave", "drop"].forEach((type) => {
      drop.addEventListener(type, () => drop.classList.remove("license-drop-over"));
    });
    drop.addEventListener("drop", (evt) => {
      evt.preventDefault();
      const file = evt.dataTransfer && evt.dataTransfer.files && evt.dataTransfer.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = () => {
        byId("license-token").value = String(reader.result || "").trim();
        activateLicenseToken();
      };
      reader.onerror = () => {
        byId("license-error").textContent = "Не удалось прочитать файл лицензии.";
      };
      reader.readAsText(file);
    });

    byId("license-crit-close-btn").addEventListener("click", closeLicenseCritModal);
    bindOverlayDismiss(byId("license-crit-overlay"), closeLicenseCritModal);

    // проба связи, текст для ИТ, повтор активации — из окна
    // «Лицензия», из баннеров (data-lic-action) и из модалки.
    const probeBtn = byId("license-probe-btn");
    probeBtn.addEventListener("click", () => runNetProbe(probeBtn));
    const itBtn = byId("license-it-copy-btn");
    itBtn.addEventListener("click", () => copyItText(itBtn));
    const retryBtn = byId("license-retry-btn");
    retryBtn.addEventListener("click", () => retryActivation(retryBtn));
    document.querySelectorAll("[data-lic-action]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const action = btn.dataset.licAction;
        if (action === "probe") runNetProbe(btn);
        else if (action === "it-text") copyItText(btn);
        else if (action === "retry") retryActivation(btn);
      });
    });
    const critProbe = byId("license-crit-probe-btn");
    critProbe.addEventListener("click", () => runNetProbe(critProbe));
  }

  // --- «Данные и телеметрия» ---
  //
  // Хаб — тонкий прокси к CLI (см. standkit_hub/consent_api.py): своей логики
  // согласий здесь нет. Раздел показывается ВСЕГДА, в т.ч. в свободной
  // редакции и без CLI рядом — там вместо переключателей #consent-unavailable
  // (тот же приём, что #license-unavailable).

  // Период опроса СОГЛАСОВАН с TTL кэша сводки на хабе (`consent_api.
  // CACHE_TTL_SEC` = 60 с, ревью Opus М9): опрашивать чаще бессмысленно —
  // ответ всё равно придёт из того же кэша, опрашивать заметно реже означало
  // бы, что переключённое из другой вкладки/CLI согласие видно с большой
  // задержкой. 60 секунд — ровно TTL, не быстрее и не медленнее его.
  const CONSENT_POLL_MS = 60000;

  const CONSENT_FIELDS = [
    ["analytics", "consent-analytics"],
    ["attach_logs", "consent-attach-logs"],
    ["pattern_submission", "consent-pattern-submission"],
    ["candidate_submission", "consent-candidate-submission"],
  ];

  let lastConsent = null;

  /** Ставит переключатели формы по ответу CLI. Каждое поле — объект
   * `{value, decided, decided_at}` (контракт `consent-info --json`); здесь
   * нужно только `value`, `decided`/`decided_at` идут в текст ниже. */
  function applyConsentToggles(snapshot) {
    CONSENT_FIELDS.forEach(([field, elementId]) => {
      const input = byId(elementId);
      if (!input) return;
      const entry = snapshot[field] || {};
      input.checked = Boolean(entry.value);
    });
  }

  /** Есть ли неотправленные накопленные данные телеметрии. CLI-контракт
   * переезжает с `pending_days` (число суток — по факту недостижимое, глубже
   * периода истории у CLI нет) на `has_pending` (bool); на время
   * рассинхронизации веток принимаются ОБА варианта, иначе ветки блокируют
   * друг друга (ревью Opus В5): `has_pending`, если он есть, иначе истинность
   * `pending_days`. */
  function consentHasPending(telemetry) {
    if (Object.prototype.hasOwnProperty.call(telemetry, "has_pending")) {
      return Boolean(telemetry.has_pending);
    }
    return Boolean(Number(telemetry.pending_days));
  }

  /** Строка состояния: «последняя отправка: … · накоплено: … · приёмник: …
   * · установка …<хвост>». Приёмник — ТОЛЬКО хост (см. contract
   * telemetry.backend_host), без схемы и пути — иначе строка выглядит как
   * кликабельный адрес, которым не является. */
  function renderConsentTelemetryStatus(snapshot) {
    const el = byId("consent-telemetry-status");
    if (!el) return;
    const telemetry = snapshot.telemetry || {};
    const lastSent = telemetry.last_sent_at ? formatDate(telemetry.last_sent_at) : "не было";
    const pendingText = consentHasPending(telemetry)
      ? "есть неотправленные данные"
      : "нет неотправленных данных";
    const backendHost = telemetry.backend_host || "—";
    const tail = snapshot.install_id_tail ? `…${snapshot.install_id_tail}` : "—";
    el.textContent =
      `последняя отправка: ${lastSent} · накоплено: ${pendingText} · ` +
      `приёмник: ${backendHost} · установка ${tail}`;
  }

  function renderConsentEulaStatus(snapshot) {
    const el = byId("consent-eula-status");
    if (!el) return;
    el.textContent = snapshot.eula_accepted_at
      ? `Соглашение принято: ${formatDate(snapshot.eula_accepted_at)}`
      : "Соглашение не принято";
  }

  /** Предупреждение о повреждённом файле согласий (ревью Opus В4): CLI при
   * `consent_file_corrupted: true` отдаёт умолчания, но САМ файл не
   * перезаписывает — первое же переключение здесь запишет его заново.
   * Раздел обязан сказать это ДО клика, иначе выглядит как «настоящие»
   * значения, которых на диске нет вовсе. */
  function renderConsentCorruptedWarning(snapshot) {
    const el = byId("consent-corrupted-warning");
    if (!el) return;
    if (!snapshot.consent_file_corrupted) {
      el.hidden = true;
      el.textContent = "";
      return;
    }
    el.hidden = false;
    el.textContent =
      "Файл согласий повреждён — показаны умолчания. Изменение любого " +
      "переключателя перезапишет файл." +
      (snapshot.detail ? ` (${snapshot.detail})` : "");
  }

  function renderConsentPane(snapshot) {
    const unavailable = byId("consent-unavailable");
    const content = byId("consent-content");
    if (!snapshot.available) {
      content.hidden = true;
      unavailable.hidden = false;
      unavailable.textContent =
        `Проверить согласия не удалось: ${snapshot.reason || "CLI BPMkit недоступен"}. ` +
        "Укажите путь к CLI в «Настройки → Основные», поле «CLI BPMkit».";
      return;
    }
    unavailable.hidden = true;
    content.hidden = false;
    applyConsentToggles(snapshot);
    renderConsentTelemetryStatus(snapshot);
    renderConsentEulaStatus(snapshot);
    renderConsentCorruptedWarning(snapshot);
  }

  function applyConsent(snapshot) {
    lastConsent = snapshot;
    renderConsentPane(snapshot);
  }

  async function refreshConsent() {
    try {
      const data = await apiGet("/api/consent");
      applyConsent(data);
      byId("consent-error").textContent = "";
    } catch (e) {
      byId("consent-error").textContent = describeApiError(e);
    }
  }

  /** Один переключатель → один POST с ровно одним изменённым флагом.
   * Отдельные запросы, а не «собрать все четыре и отправить одним» — так
   * промах в одном чекбоксе откатывается сам собой (ответ несёт свежий
   * снимок), не трогая остальные три. */
  async function sendConsentFlag(field, value) {
    const statusEl = byId("consent-status");
    const errorEl = byId("consent-error");
    statusEl.textContent = "Сохранение…";
    try {
      const data = await apiSend("POST", "/api/consent", { [field]: value });
      applyConsent(data);
      statusEl.textContent = "Сохранено";
      errorEl.textContent = "";
    } catch (e) {
      // Откат чекбокса на предыдущее значение — иначе UI показывает состояние,
      // которого сервер не подтвердил.
      if (lastConsent) applyConsentToggles(lastConsent);
      statusEl.textContent = "";
      errorEl.textContent = describeApiError(e);
    }
  }

  function openConsentPreview() {
    const overlay = byId("consent-preview-overlay");
    if (!overlay) return;
    const text = (lastConsent && lastConsent.preview) || "Предпросмотр недоступен.";
    // textContent, НЕ innerHTML: preview — текст от CLI, доверять ему как
    // разметке нельзя (см. комментарий у самой модалки в index.html).
    byId("consent-preview-text").textContent = text;
    overlay.hidden = false;
  }

  function closeConsentPreview() {
    const overlay = byId("consent-preview-overlay");
    if (overlay) overlay.hidden = true;
  }

  function setupConsentPane() {
    CONSENT_FIELDS.forEach(([field, elementId]) => {
      const input = byId(elementId);
      if (!input) return;
      input.addEventListener("change", () => sendConsentFlag(field, input.checked));
    });
    const previewBtn = byId("consent-preview-btn");
    if (previewBtn) previewBtn.addEventListener("click", openConsentPreview);
    const closeBtn = byId("consent-preview-close-btn");
    if (closeBtn) closeBtn.addEventListener("click", closeConsentPreview);
    const closeFooterBtn = byId("consent-preview-close-footer-btn");
    if (closeFooterBtn) closeFooterBtn.addEventListener("click", closeConsentPreview);
    const overlay = byId("consent-preview-overlay");
    if (overlay) bindOverlayDismiss(overlay, closeConsentPreview);
  }

  // --- режим данных стенда (GET/POST /api/data-mode) ---
  //
  // Поле записи реестра: BPMkit читает его на каждом вызове инструмента. Форма перечитывается
  // при открытии раздела и после сохранения, а не по таймеру — иначе опрос стирал бы набранное.

  let lastDataMode = null;

  function dataModeEntry() {
    const name = byId("data-mode-stand").value;
    return ((lastDataMode && lastDataMode.stands) || []).find((item) => item.name === name) || null;
  }

  function dataModeNote(entry) {
    if (entry.on_server) {
      return "Режим этого стенда задаёт администратор BPMkit Server в панели сервера.";
    }
    if (entry.broken) {
      return "В реестре записано незнакомое значение режима — BPMkit считает его «Только структура».";
    }
    if (entry.mode === "masked" && !entry.mask_columns.length) {
      return "Помеченных полей нет: данные уходят как в режиме «Полный».";
    }
    return "";
  }

  /** Поля формы по выбранному стенду. */
  function renderDataModeEntry() {
    const entry = dataModeEntry();
    if (!entry) return;
    byId("data-mode-mode").value = entry.mode;
    byId("data-mode-columns").value = entry.mask_columns.join("\n");
    ["data-mode-mode", "data-mode-columns", "data-mode-save-btn"].forEach((id) => {
      byId(id).disabled = entry.on_server;
    });
    const note = dataModeNote(entry);
    byId("data-mode-note").hidden = !note;
    byId("data-mode-note").textContent = note;
  }

  function fillSelect(select, options, value) {
    select.replaceChildren(...options.map(([optionValue, label]) => {
      const option = document.createElement("option");
      option.value = optionValue;
      option.textContent = label;
      return option;
    }));
    if (options.some(([optionValue]) => optionValue === value)) select.value = value;
  }

  function applyDataMode(info) {
    const previous = byId("data-mode-stand").value;
    lastDataMode = info;
    const names = info.stands.map((item) => item.name);
    byId("data-mode-empty").hidden = names.length > 0;
    byId("data-mode-form").hidden = names.length === 0;
    fillSelect(byId("data-mode-mode"), info.modes.map((item) => [item.value, item.label]), "full");
    fillSelect(byId("data-mode-stand"), names.map((name) => [name, name]),
      names.includes(previous) ? previous : info.default);
    renderDataModeEntry();
  }

  async function refreshDataMode() {
    try {
      applyDataMode(await apiGet("/api/data-mode"));
      byId("data-mode-error").textContent = "";
    } catch (e) {
      byId("data-mode-error").textContent = describeApiError(e);
    }
  }

  async function saveDataMode() {
    const button = byId("data-mode-save-btn");
    const statusEl = byId("data-mode-status");
    button.disabled = true;
    statusEl.textContent = "Сохранение…";
    byId("data-mode-error").textContent = "";
    try {
      const info = await apiSend("POST", "/api/data-mode", {
        stand: byId("data-mode-stand").value,
        mode: byId("data-mode-mode").value,
        mask_columns: byId("data-mode-columns").value.split(/[\s,;]+/).filter(Boolean),
      });
      button.disabled = false;
      applyDataMode(info);
      statusEl.textContent = "Сохранено";
    } catch (e) {
      // Набранное остаётся в форме: отказ чаще всего про одно имя колонки.
      button.disabled = false;
      statusEl.textContent = "";
      byId("data-mode-error").textContent = describeApiError(e);
    }
  }

  function setupDataModeBlock() {
    byId("data-mode-stand").addEventListener("change", () => {
      byId("data-mode-status").textContent = "";
      byId("data-mode-error").textContent = "";
      renderDataModeEntry();
    });
    byId("data-mode-save-btn").addEventListener("click", saveDataMode);
    document.querySelectorAll('[data-pane="consent"]').forEach((el) => {
      if (el.tagName === "BUTTON") el.addEventListener("click", refreshDataMode);
    });
  }

  // --- нативный выбор файла/каталога (POST /api/pick) ---
  //
  // Браузерный <input type="file"> отдаёт содержимое файла, но не путь, а полям
  // настроек нужен именно путь. Диалог поднимает сама ОС (см.
  // standkit_hub/pick_dialog.py); отмена и «диалога на этой машине нет» —
  // разные исходы, и второй обязан сказать «введите путь руками».

  async function pickPath(options) {
    try {
      const data = await apiSend("POST", "/api/pick", {
        kind: options.kind || "file",
        title: options.title || "",
        initial: options.initial || "",
        filter: options.filter || "",
      });
      if (data && data.path) return data.path;
      if (data && data.error) {
        toast("Диалог выбора недоступен на этой машине — введите путь вручную.");
      }
      return null;
    } catch (e) {
      toast(`Диалог выбора не открыт: ${describeApiError(e)}`);
      return null;
    }
  }

  function setupPickButtons() {
    document.querySelectorAll(".pick-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const form = document.getElementById("settings-form");
        const input = form.elements.namedItem(btn.dataset.pickFor);
        if (!input) return;
        btn.disabled = true;
        try {
          const path = await pickPath({
            kind: btn.dataset.pick || "file",
            title: btn.dataset.pick === "dir" ? "Выберите папку" : "Выберите файл",
            initial: input.value || "",
          });
          if (path) input.value = path;
        } finally {
          btn.disabled = false;
        }
      });
    });
  }

  // --- строка состояния ---

  function updateStatuslinePatterns(status) {
    const target = byId("sl-patterns");
    if (!target) return;
    const block = patternsBlock(status);
    if (!status || !block.last_run_at) {
      target.hidden = true;
      target.textContent = "";
      return;
    }
    target.hidden = false;
    target.textContent = "";
    target.appendChild(document.createTextNode("паттерны "));
    const b = document.createElement("b");
    b.textContent = `обновлены ${describeMoment(block.last_run_at)}`;
    target.appendChild(b);
  }

  function updateStatuslineStands(stands) {
    const target = byId("sl-stands");
    if (!target) return;
    const total = (stands || []).length;
    const running = (stands || []).filter(
      (s) => s && s.process && s.process.state === "ok"
    ).length;
    target.textContent = "";
    target.appendChild(document.createTextNode("стендов: "));
    const totalEl = document.createElement("b");
    totalEl.textContent = String(total);
    target.appendChild(totalEl);
    target.appendChild(document.createTextNode(", работает "));
    const runEl = document.createElement("b");
    runEl.textContent = String(running);
    target.appendChild(runEl);
  }

  // --- настройки ---

  const SETTINGS_FIELDS = [
    "registry_path",
    "run_dir",
    "log_dir",
    "refresh_interval_sec",
    "idle_shutdown_min",
    "agent_host",
    "agent_port",
    "token_ref",
    "readonly_token_ref",
    "tls_cert",
    "tls_key",
    "tls_client_ca",
    "audit_log",
    "lockout_max_failures",
    "lockout_window_sec",
    "remote_host",
    "remote_port",
    "remote_profile",
    "remote_token_ref",
  ];

  // Поля блока «Агент (расширенное)» — зеркалят флаги CLI standkit-agent и
  // нужны только администратору хоста удалённого стенда. Список отдельно от
  // SETTINGS_FIELDS, потому что по нему решается, показывать ли блок вообще.
  const AGENT_FIELDS = [
    "agent_host",
    "agent_port",
    "token_ref",
    "readonly_token_ref",
    "tls_cert",
    "tls_key",
    "tls_client_ca",
    "audit_log",
    "lockout_max_failures",
    "lockout_window_sec",
  ];

  let currentAgents = [];

  // Поля, которые имеет смысл валидировать на клиенте до отправки: пользователь
  // получает ответ мгновенно и рядом с полем, а не общей строкой ошибки снизу.
  const PORT_FIELDS = ["agent_port", "remote_port"];
  const POSITIVE_INT_FIELDS = [
    "refresh_interval_sec",
    "lockout_max_failures",
    "lockout_window_sec",
  ];
  const PATH_FIELDS = ["registry_path", "run_dir", "log_dir", "tls_cert", "tls_key", "tls_client_ca", "audit_log"];

  // Символы, недопустимые в пути и на Windows, и на Linux. Полноценную проверку
  // существования делает сервер — здесь отсекаем только заведомый мусор
  // (например, вставленную из терминала команду вместо пути).
  const BAD_PATH_CHARS = /[<>"|?*\r\n\t]/;

  function fieldLabel(input) {
    const label = input.closest("label");
    if (!label) return input.name;
    const text = label.childNodes[0] && label.childNodes[0].textContent;
    return (text || input.name).trim();
  }

  function setFieldError(input, message) {
    const label = input.closest("label") || input.parentElement;
    if (!label) return;
    let errorEl = label.querySelector(".field-error");
    if (!message) {
      if (errorEl) errorEl.remove();
      input.removeAttribute("aria-invalid");
      return;
    }
    if (!errorEl) {
      errorEl = document.createElement("small");
      errorEl.className = "field-error";
      label.appendChild(errorEl);
    }
    errorEl.textContent = message;
    input.setAttribute("aria-invalid", "true");
  }

  /**
   * Проверяет форму настроек на клиенте. Возвращает список сообщений об
   * ошибках (пустой — всё в порядке) и подсвечивает проблемные поля.
   *
   * Это удобство, а не защита: сервер валидирует то же самое независимо —
   * форма не единственный способ записать конфиг.
   */
  function validateSettingsForm(form) {
    const problems = [];
    SETTINGS_FIELDS.forEach((field) => {
      const input = form.elements.namedItem(field);
      if (!input) return;
      setFieldError(input, "");
      const raw = (input.value || "").trim();
      if (!raw) return; // пустое поле = «взять дефолт», это законно

      if (PORT_FIELDS.includes(field)) {
        const port = Number(raw);
        if (!Number.isInteger(port) || port < 1 || port > 65535) {
          const msg = "порт должен быть целым числом от 1 до 65535";
          setFieldError(input, msg);
          problems.push(`${fieldLabel(input)}: ${msg}`);
        }
        return;
      }

      if (POSITIVE_INT_FIELDS.includes(field)) {
        const value = Number(raw);
        if (!Number.isFinite(value) || value < 1) {
          const msg = "значение должно быть положительным числом";
          setFieldError(input, msg);
          problems.push(`${fieldLabel(input)}: ${msg}`);
        }
        return;
      }

      if (PATH_FIELDS.includes(field) && BAD_PATH_CHARS.test(raw)) {
        const msg = "путь содержит недопустимые символы";
        setFieldError(input, msg);
        problems.push(`${fieldLabel(input)}: ${msg}`);
      }
    });

    currentAgents.forEach((agent, idx) => {
      const hasAny = (agent.name || agent.url || agent.token_ref || "").length > 0;
      if (!hasAny) return;
      if (!agent.name) problems.push(`Удалённый агент №${idx + 1}: не указано имя`);
      if (!agent.url) {
        problems.push(`Удалённый агент №${idx + 1}: не указан url`);
      } else if (!/^https?:\/\/.+/i.test(agent.url.trim())) {
        problems.push(`Удалённый агент №${idx + 1}: url должен начинаться с http:// или https://`);
      }
    });

    // Интервалы канала обновлений. Проверяются ЯВНЫМ списком полей секции
    // (COMPANION_SETTINGS_MAP), а не через SETTINGS_FIELDS: секция вложенная и
    // в плоский список не входит. Без этой проверки мусор в поле просто не
    // уехал бы на сервер (см. collectCompanionSettings) — то есть пользователь
    // увидел бы «Настройки сохранены» и прежнее значение в поле.
    COMPANION_SETTINGS_MAP.forEach(([field, _path, unit]) => {
      if (!unit) return;
      const input = form.elements.namedItem(field);
      if (!input) return;
      setFieldError(input, "");
      const raw = (input.value || "").trim();
      if (!raw) return; // пусто = «оставить прежнее значение»
      const value = Number(raw);
      if (!Number.isFinite(value) || value < 1) {
        const msg = "интервал должен быть положительным числом";
        setFieldError(input, msg);
        problems.push(`${fieldLabel(input)}: ${msg}`);
      }
    });

    return problems;
  }

  /**
   * Показывает блок «Агент (расширенное)» только тогда, когда он может
   * понадобиться: в реестре есть хотя бы один стенд с transport=agent, либо
   * уже настроен удалённый агент, либо какое-то из полей блока непусто
   * (иначе пользователь не смог бы увидеть то, что сам когда-то ввёл).
   */
  function updateAgentBlockVisibility(stands) {
    const block = document.getElementById("settings-agent-advanced");
    if (!block) return;
    const form = document.getElementById("settings-form");
    const hasAgentStand = (stands || []).some(
      (s) => s && s.process && s.process.transport === "agent"
    );
    const hasRemoteAgents = currentAgents.length > 0;
    const hasFilledField = AGENT_FIELDS.some((field) => {
      const input = form && form.elements.namedItem(field);
      return input && String(input.value || "").trim() !== "";
    });
    block.hidden = !(hasAgentStand || hasRemoteAgents || hasFilledField);
  }

  function renderAgentsList() {
    const container = document.getElementById("agents-list");
    container.innerHTML = "";
    currentAgents.forEach((agent, idx) => {
      const row = document.createElement("div");
      row.className = "agent-row";
      row.innerHTML = `
        <input type="text" placeholder="имя" data-field="name" value="${agent.name || ""}" />
        <input type="text" placeholder="url (https://host:8765)" data-field="url" value="${agent.url || ""}" />
        <input type="text" placeholder="token_ref" data-field="token_ref" value="${agent.token_ref || ""}" />
        <button type="button" data-idx="${idx}">Удалить</button>
      `;
      row.querySelectorAll("input").forEach((input) => {
        input.addEventListener("input", () => {
          currentAgents[idx][input.dataset.field] = input.value;
        });
      });
      row.querySelector("button").addEventListener("click", () => {
        currentAgents.splice(idx, 1);
        renderAgentsList();
      });
      container.appendChild(row);
    });

    const counter = document.getElementById("remote-agents-count");
    if (counter) {
      counter.textContent = currentAgents.length ? ` — настроено: ${currentAgents.length}` : "";
    }
  }

  // --- настройки канала обновлений: вложенная секция в плоской форме ---
  //
  // SETTINGS_FIELDS/loadSettings/setupSettingsForm работают с ПЛОСКИМИ именами
  // полей: имя поля = ключ конфига. У канала конфиг вложенный
  // (companion.patterns.interval_sec), и подобрать его плоскими именами можно
  // было бы только соглашением вида «подчёркивание = уровень вложенности» —
  // молчаливым правилом, о которое спотыкается первый же ключ с подчёркиванием
  // в имени (их тут два: interval_sec, update_mode).
  //
  // Поэтому секция собирается и разбирается ЯВНОЙ парой функций ниже. Цена —
  // одна таблица соответствия; выигрыш — форма остаётся честной: имя поля не
  // притворяется ключом конфига, а единицы измерения (минуты/часы против
  // секунд) конвертируются в одном месте, а не в трёх.

  // Поле формы → [путь в конфиге, множитель к секундам]. Множитель 1 означает
  // «не число времени» (строка/флаг).
  //
  // из карты убраны три поля, которых больше нет ни в форме, ни в
  // ответе /api/settings (server._UI_HIDDEN_COMPANION_FIELDS): backend_url —
  // адрес издателя, revocations.* — цикл отзыва (он всегда включён и тикает с
  // частотой паттернов), require_pattern_signature — строгий режим, который
  // сегодня просто выключил бы доставку. Интервал паттернов показывается в
  // ЧАСАХ: дефолт 6 часов в минутах читается как 360 и выглядит опечаткой.
  const COMPANION_SETTINGS_MAP = [
    ["companion_enabled", ["enabled"], 0],
    ["companion_mcp_cli", ["mcp_cli"], 0],
    ["companion_patterns_interval_hours", ["patterns", "interval_sec"], 3600],
    // режим обновлений MCP (auto/notify/off) вместо прежних флажков «проверять по
    // расписанию» (releases.enabled — теперь зеркало режима, его ведёт сервер) и
    // «скачивать заранее» (auto_stage_release — только для чтения старых конфигов).
    ["companion_update_mode", ["update_mode"], 0],
    ["companion_releases_interval_hours", ["releases", "interval_sec"], 3600],
  ];

  function companionSettingValue(companion, path) {
    let node = companion;
    for (const key of path) {
      if (node === null || node === undefined) return undefined;
      node = node[key];
    }
    return node;
  }

  /** Разложить вложенную секцию `companion` из ответа /api/settings по полям формы. */
  function fillCompanionSettings(form, companion) {
    const data = companion || {};
    COMPANION_SETTINGS_MAP.forEach(([field, path, unit]) => {
      const input = form.elements.namedItem(field);
      if (!input) return;
      const value = companionSettingValue(data, path);
      if (input.type === "checkbox") {
        input.checked = !!value;
        return;
      }
      if (unit) {
        // Секунды → минуты/часы. Округляем вверх: округление вниз способно
        // опустить значение ниже серверного минимума, и сервер поджал бы его
        // обратно — поле «прыгало» бы при каждом сохранении.
        const seconds = Number(value);
        input.value = Number.isFinite(seconds) && seconds > 0
          ? String(Math.ceil(seconds / unit))
          : "";
        return;
      }
      input.value = value === undefined || value === null ? "" : String(value);
    });
    const rail = document.getElementById("rail-updates");
    if (rail) {
      rail.title = data.enabled === false
        ? "Канал обновлений выключен"
        : "Канал обновлений включён";
    }
  }

  /** Собрать вложенную секцию `companion` из полей формы для POST /api/settings. */
  function collectCompanionSettings(form) {
    const companion = {};
    COMPANION_SETTINGS_MAP.forEach(([field, path, unit]) => {
      const input = form.elements.namedItem(field);
      if (!input) return;
      let value;
      if (input.type === "checkbox") {
        value = input.checked;
      } else if (unit) {
        const amount = Number(input.value);
        // Пустое/битое поле не отправляем вовсе: сервер сохранит прежнее
        // значение (секция мержится), а не подставит ноль, который он же
        // потом поджал бы до минимума.
        if (!Number.isFinite(amount) || amount <= 0) return;
        value = Math.round(amount * unit);
      } else {
        value = String(input.value || "").trim();
        // Режим не выбран (настройки канала не прочитаны или в файле незнакомое
        // значение — сервер его не отдаёт): не отправляем, файл сохранит как было.
        if (field === "companion_update_mode" && !value) return;
      }
      const target = path.length === 1 ? companion : (companion[path[0]] = companion[path[0]] || {});
      target[path[path.length - 1]] = value;
    });
    return companion;
  }

  async function loadSettings() {
    const data = await apiGet("/api/settings");
    const form = document.getElementById("settings-form");
    const defaults = data.defaults || {};
    SETTINGS_FIELDS.forEach((field) => {
      const input = form.elements.namedItem(field);
      if (!input) return;
      input.value = data[field] ?? "";
      setFieldError(input, "");
      // Пустое поле означает «взять дефолт» — показываем, какой именно, чтобы
      // пользователю не приходилось гадать или лезть в --help.
      const fallback = defaults[field];
      // Сервер для run_dir/log_dir отдаёт пустой дефолт (резолв каталога идёт
      // позже), а «не задано» читалось как «диспетчер работает без каталога».
      // Показываем фактический каталог по умолчанию (приёмка 16.09.2026).
      const KNOWN_DEFAULTS = {
        run_dir: "по умолчанию: ~\\.standkit\\run",
        log_dir: "по умолчанию: ~\\.standkit\\logs",
      };
      input.placeholder =
        fallback === undefined || fallback === null || fallback === ""
          ? (KNOWN_DEFAULTS[field] || "не задано")
          : String(fallback);
    });
    form.elements.namedItem("insecure").checked = !!data.insecure;
    REMOTE_CHECKS.forEach((field) => {
      const input = form.elements.namedItem(field);
      if (input) input.checked = !!data[field];
    });
    updateRemoteQueryWarning();
    // Тема — из конфига (источник правды). Обычно совпадает с тем, что уже
    // подставил сервер в <html data-theme>; расхождение возможно, если конфиг
    // правили снаружи (руками, вторым экземпляром хаба).
    applyTheme(data.theme);
    // Интервал автообновления применяем сразу после сохранения настроек —
    // не дожидаясь следующего ответа /api/stands.
    applyRefreshInterval(data.refresh_interval_sec);
    currentAgents = (data.agents || []).map((a) => ({ ...a }));
    renderAgentsList();
    updateAgentBlockVisibility(lastStandsData);
    // Вложенная секция канала — отдельной функцией (см. комментарий выше).
    fillCompanionSettings(form, data.companion);
    await refreshSecretStatuses();
  }

  async function refreshSecretStatuses() {
    for (const field of ["token_ref", "readonly_token_ref", "remote_token_ref"]) {
      const statusEl = document.querySelector(`[data-ref-status="${field}"]`);
      const input = document.getElementById("settings-form").elements.namedItem(field);
      const ref = input ? input.value : "";
      if (!statusEl) continue;
      if (!ref) {
        statusEl.textContent = "";
        continue;
      }
      try {
        const data = await apiGet(`/api/secret/${encodeURIComponent(ref)}`);
        paintSecretStatus(statusEl, data.state || (data.has_secret ? "present" : "absent"));
      } catch (e) {
        statusEl.textContent = `ошибка: ${describeApiError(e)}`;
      }
    }
  }

  function setupSettingsForm() {
    const form = document.getElementById("settings-form");

    // Нативная проверка number-полей (min/max) блокирует отправку формы МОЛЧА,
    // если проблемное поле лежит в НЕАКТИВНОМ разделе рейки: браузеру некуда
    // показать подсказку у невидимого элемента, и кнопка «Сохранить» просто
    // перестаёт отвечать — ни ошибки, ни сохранения. Поймано на разделе
    // «Обновления» (интервалы с min), но касается любого скрытого раздела.
    // Событие invalid НЕ всплывает — слушаем на фазе захвата, открываем раздел
    // и передаём фокус, чтобы человек увидел и подсказку, и само поле.
    form.addEventListener(
      "invalid",
      (evt) => {
        const field = evt.target;
        if (!field || !field.closest) return;
        const pane = field.closest(".settings-pane");
        if (pane && pane.dataset.pane && !pane.classList.contains("active")) {
          selectSettingsPane(pane.dataset.pane);
        }
      },
      true
    );

    form.addEventListener("submit", async (evt) => {
      evt.preventDefault();
      const statusEl = document.getElementById("settings-status");
      statusEl.textContent = "";
      statusEl.classList.remove("status-error");

      const problems = validateSettingsForm(form);
      if (problems.length) {
        statusEl.textContent =
          problems.length === 1
            ? `Не сохранено — ${problems[0]}`
            : `Не сохранено — ошибок: ${problems.length}. ${problems.join("; ")}`;
        statusEl.classList.add("status-error");
        toast("Настройки не сохранены — проверьте выделенные поля");
        const firstBad = form.querySelector('[aria-invalid="true"]');
        if (firstBad) {
          // Поле может лежать в ДРУГОМ разделе рейки: без переключения человек
          // видит только «не сохранено» и ни одного подсвеченного поля —
          // ровно та немая кнопка «Сохранить», из-за которой в форме появился
          // перехват события invalid (см. ниже).
          const pane = firstBad.closest(".settings-pane");
          if (pane && pane.dataset.pane) selectSettingsPane(pane.dataset.pane);
          firstBad.focus();
        }
        return;
      }

      const payload = {};
      SETTINGS_FIELDS.forEach((field) => {
        const input = form.elements.namedItem(field);
        if (!input) return;
        payload[field] = input.type === "number" ? Number(input.value) : input.value;
      });
      payload.insecure = form.elements.namedItem("insecure").checked;
      REMOTE_CHECKS.forEach((field) => {
        const input = form.elements.namedItem(field);
        if (input) payload[field] = !!input.checked;
      });
      payload.agents = currentAgents;
      // Вложенная секция канала: собирается отдельно и уходит одним объектом,
      // сервер мержит её поверх текущей и сам поджимает интервалы к минимуму.
      payload.companion = collectCompanionSettings(form);
      try {
        // Тему в payload сознательно НЕ кладём: её меняет только переключатель
        // в шапке, а сервер мержит тело поверх текущего конфига — значение
        // сохранится само.
        const saved = await apiSend("POST", "/api/settings", payload);
        statusEl.textContent = "Настройки сохранены";
        // Строка статуса живёт в разделе «Основные», а «Сохранить» есть в
        // каждом: без тоста подтверждение уезжало бы на невидимый экран.
        toast("Настройки сохранены");
        // Новый refresh_interval_sec применяем немедленно, без перезагрузки
        // страницы (старый таймер снимается внутри applyRefreshInterval).
        applyRefreshInterval(saved && saved.refresh_interval_sec);
        // Сервер мог поджать интервал канала к минимуму — показываем то, что
        // реально сохранено, иначе форма врала бы про собственное значение.
        fillCompanionSettings(form, saved && saved.companion);
        // Настройки канала могли измениться — обновляем вкладку «Обновления»
        // сразу, а не при следующем заходе на неё.
        if (companionAvailable) refreshCompanionStatus({ quiet: true });
        // Путь к CLI BPMkit мог измениться — сводка лицензии, снятая по старому
        // пути, устарела ровно в этот момент (сервер сбрасывает свой кэш там же).
        refreshLicense();
        await refreshSecretStatuses();
        refreshRemoteStatus();
      } catch (e) {
        statusEl.textContent = `Ошибка сохранения: ${describeApiError(e)}`;
        toast(`Ошибка сохранения: ${describeApiError(e)}`);
      }
    });

    document.getElementById("add-agent-btn").addEventListener("click", () => {
      currentAgents.push({ name: "", url: "", token_ref: "" });
      renderAgentsList();
      // Появился удалённый агент — параметры демона стали релевантны.
      updateAgentBlockVisibility(lastStandsData);
    });

    document.querySelectorAll(".set-secret-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const fieldName = btn.dataset.refField;
        const input = form.elements.namedItem(fieldName);
        const ref = input ? input.value : "";
        if (!ref) {
          window.alert("Сначала укажите ссылку на секрет (*_ref) в поле выше.");
          return;
        }
        const value = window.prompt(`Значение секрета для '${ref}' (не будет отображено повторно):`);
        if (value === null || value === "") return;
        try {
          await apiSend("POST", `/api/secret/${encodeURIComponent(ref)}`, { value });
          await refreshSecretStatuses();
        } catch (e) {
          window.alert(`Не удалось задать секрет: ${describeApiError(e)}`);
        }
      });
    });

    document.getElementById("install-shortcut-btn").addEventListener("click", async () => {
      const statusEl = document.getElementById("settings-status");
      try {
        const data = await apiSend("POST", "/api/shortcut/install");
        statusEl.textContent = data.message;
      } catch (e) {
        statusEl.textContent = `Ошибка: ${describeApiError(e)}`;
      }
    });
  }

  // --- инициализация ---

  function init() {
    setupTheme();
    setupViewToggle();
    setupScenes();
    setupElevation();
    setupRegisterModal();
    setupAgentTab();
    setupRemoteModeTab();
    setupMcpPane();
    setupUpdatesDialog();
    setupLicensePane();
    setupDiagBundle();
    setupConsentPane();
    setupDataModeBlock();
    setupPickButtons();
    setupSettingsForm();
    setupStatePanel();
    setupHelpMenu();
    setupActionStatus();
    document.getElementById("refresh-stands-btn").addEventListener("click", refreshStandsWithFeedback);

    // Быстрая первая отрисовка (?probe=0) + полный статус вторым запросом.
    firstPaint();
    // Push-обновления; при их отсутствии работает резервный таймер ниже.
    setupEventStream();
    refreshAgentStatus();
    refreshRemoteStatus();
    loadVersionInfo();
    // Статус канала спрашивается сразу, ещё до открытия окна обновлений: только
    // так бейдж «есть новая версия / нужен перезапуск» может зажечься на кнопке
    // в шапке у человека, который в окно не заглядывает.
    refreshCompanionStatus({ quiet: true });
    // self-version (диспетчер по PyPI) опрашивается всегда, независимо от
    // канала издателя — это единственная карточка обновлений свободной редакции, и
    // её бейдж обязан загораться, даже когда /api/companion/status отвечает 503.
    refreshSelfVersion({ quiet: true });
    // редкий фоновый опрос канала — иначе уведомление «найдено обновление»
    // и заголовок вкладки срабатывали бы только при открытом окне «Обновления».
    setInterval(() => {
      if (companionAvailable && !updatesDialogIsOpen()) refreshCompanionStatus({ quiet: true });
      if (!updatesDialogIsOpen()) refreshSelfVersion({ quiet: true });
    }, COMPANION_BACKGROUND_POLL_MS);
    // Хост с MCP открывают в другом окне: по возвращении сюда чип не ждёт фонового опроса.
    window.addEventListener("focus", () => {
      if (companionAvailable && !updatesDialogIsOpen()) refreshCompanionStatus({ quiet: true });
    });
    setupUpdateNotifications();
    // Лицензия — тоже сразу: баннер «истекает через 3 дня» обязан появиться до
    // того, как человек что-то нажмёт, а не после захода в настройки.
    refreshLicense();
    setInterval(refreshLicense, LICENSE_POLL_MS);
    // Согласия — раздел независимый от лицензии (виден и без неё). Интервал —
    // CONSENT_POLL_MS, согласованный с TTL кэша сводки на хабе (60 с).
    refreshConsent();
    refreshDataMode();
    setInterval(refreshConsent, CONSENT_POLL_MS);
    refreshElevation();
    loadSettings().catch((e) => {
      document.getElementById("settings-status").textContent = `Ошибка загрузки настроек: ${describeApiError(e)}`;
    });

    // Стартовый период — дефолтный; реальный refresh_interval_sec приедет с
    // первым же ответом /api/stands и перезаведёт таймер (applyRefreshInterval).
    restartBackgroundTimer();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
