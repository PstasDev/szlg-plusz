(() => {
  "use strict";

  const manager = window.CookieConsent;
  if (!manager || typeof manager.run !== "function") return;

  const config = window.SZLGConsentConfig || {};
  const configuredServices = config.services || {};
  const optionalCategories = config.optionalCategories || {};
  const analyticsScripts = Array.from(
    document.querySelectorAll('script[data-category="analytics"]'),
  );
  const serviceNames = new Set(Object.keys(configuredServices));

  analyticsScripts.forEach((script) => {
    const serviceName = script.dataset.service;
    if (serviceName && !serviceName.startsWith("!")) serviceNames.add(serviceName);
  });

  const hasAnalytics =
    analyticsScripts.length > 0 ||
    serviceNames.size > 0 ||
    Object.prototype.hasOwnProperty.call(optionalCategories, "analytics");
  const categoryNames = new Set(Object.keys(optionalCategories));
  if (hasAnalytics) categoryNames.add("analytics");

  // Don't show a consent prompt on sites which only use necessary storage.
  if (categoryNames.size === 0) return;

  const defaultLabels = {
    cloudflare: "Cloudflare Web Analytics",
    vercel: "Vercel Web Analytics",
    speedInsights: "Vercel Speed Insights",
  };

  const analyticsServices = {};
  serviceNames.forEach((serviceName) => {
    const service = configuredServices[serviceName] || {};
    analyticsServices[serviceName] = {
      label: service.label || defaultLabels[serviceName] || serviceName,
      ...(typeof service.onAccept === "function" ? { onAccept: service.onAccept } : {}),
      ...(typeof service.onReject === "function" ? { onReject: service.onReject } : {}),
      ...(Array.isArray(service.cookies) ? { cookies: service.cookies } : {}),
    };
  });

  const hostname = window.location.hostname.toLowerCase();
  const sharedRoots = ["szlg.info", "vbeni.dev", "szlg.studio"];
  const inferredCookieDomain = sharedRoots.find(
    (root) => hostname === root || hostname.endsWith(`.${root}`),
  );
  const cookieDomain = Object.prototype.hasOwnProperty.call(config, "cookieDomain")
    ? config.cookieDomain
    : inferredCookieDomain;
  const privacyUrl = config.privacyUrl || "https://sso.szlg.info/adatvedelem/";
  const policyLink = `<a href="${privacyUrl}" target="_blank" rel="noopener noreferrer">Adatkezelési tájékoztató</a>`;
  const consentCategories = {
    necessary: {
      enabled: true,
      readOnly: true,
    },
  };

  categoryNames.forEach((categoryName) => {
    const category = optionalCategories[categoryName] || {};
    consentCategories[categoryName] = {
      enabled: false,
      ...(categoryName === "analytics" ? { services: analyticsServices } : {}),
      ...(Array.isArray(category.cookies) && category.cookies.length
        ? { autoClear: { cookies: category.cookies, reloadPage: false } }
        : {}),
    };
  });

  const optionalSummary = [];
  if (categoryNames.has("convenience")) {
    optionalSummary.push("A kényelmi beállításokat csak a választásod szerint jegyezzük meg.");
  }
  if (categoryNames.has("analytics")) {
    optionalSummary.push("Az analitikai szolgáltatásokat csak az engedélyezésed után töltjük be.");
  }
  const optionalSections = Array.from(categoryNames).map((categoryName) => {
    const category = optionalCategories[categoryName] || {};
    const defaultDescriptions = {
      analytics:
        "Az analitikai mérőkódok csak engedélyezés után töltődnek be. Egyes szolgáltatások nem használnak sütit, de analitikai adatot továbbíthatnak.",
    };
    return {
      title:
        category.label ||
        (categoryName === "analytics" ? "Analitika" : categoryName),
      description:
        category.description || defaultDescriptions[categoryName] || "",
      linkedCategory: categoryName,
    };
  });

  const emitConsentChange = () => {
    const acceptedServices = {};
    serviceNames.forEach((serviceName) => {
      acceptedServices[serviceName] = manager.acceptedService(
        serviceName,
        "analytics",
      );
    });

    document.dispatchEvent(
      new CustomEvent("szlg:consent-change", {
        detail: {
          necessary: true,
          categories: Object.fromEntries(
            Array.from(categoryNames, (categoryName) => [
              categoryName,
              manager.acceptedCategory(categoryName),
            ]),
          ),
          analytics: manager.acceptedCategory("analytics"),
          services: acceptedServices,
        },
      }),
    );
  };

  const publicApi = {
    acceptedCategory(category) {
      return category === "necessary" || manager.acceptedCategory(category);
    },
    acceptedService(service) {
      return manager.acceptedService(service, "analytics");
    },
    showPreferences() {
      manager.showPreferences();
    },
  };
  window.SZLGConsent = publicApi;

  manager.run({
    mode: "opt-in",
    revision: 2,
    respectGpc: true,
    manageScriptTags: true,
    autoClearCookies: true,
    cookie: {
      name: "szlg_cookie_consent",
      domain: cookieDomain || "",
      path: "/",
      secure: true,
      sameSite: "Lax",
      expiresAfterDays: 180,
    },
    categories: consentCategories,
    guiOptions: {
      consentModal: {
        layout: "box",
        position: "bottom right",
        equalWeightButtons: true,
      },
      preferencesModal: {
        layout: "box",
        equalWeightButtons: true,
      },
    },
    language: {
      default: "hu",
      translations: {
        hu: {
          consentModal: {
            label: "Adatvédelmi beállítások",
            title: hasAnalytics ? "Sütik és analitika" : "Sütik és beállítások",
            description:
              "A bejelentkezéshez és az oldal biztonságos működéséhez szükséges tárolók mindig aktívak. " +
              optionalSummary.join(" ") +
              " " +
              policyLink,
            acceptAllBtn: "Összes engedélyezése",
            acceptNecessaryBtn: "Csak a szükségesek",
            showPreferencesBtn: "Beállítások",
            footer: policyLink,
          },
          preferencesModal: {
            title: hasAnalytics ? "Süti- és analitikai beállítások" : "Süti-beállítások",
            acceptAllBtn: "Összes engedélyezése",
            acceptNecessaryBtn: "Csak a szükségesek",
            savePreferencesBtn: "Beállítások mentése",
            closeIconLabel: "Bezárás",
            sections: [
              {
                title: "A választásod",
                description:
                  "A választás ezen a domainen, ebben a böngészőben érvényes. Bármikor módosíthatod a Süti-beállítások hivatkozással.",
              },
              {
                title: "Szükséges működés",
                description:
                  "A bejelentkezéshez, a munkamenethez és a biztonsághoz szükséges tárolók. Ezek kikapcsolása nélkül az oldal egyes funkciói nem működnének.",
                linkedCategory: "necessary",
              },
              ...optionalSections,
              {
                title: "További információ",
                description: policyLink,
              },
            ],
          },
        },
      },
    },
    onConsent: emitConsentChange,
    onFirstConsent: () => {
      emitConsentChange();
      if (Array.from(categoryNames).some((name) => !manager.acceptedCategory(name))) {
        // The server clears rejected HttpOnly convenience cookies on reload.
        window.location.reload();
      }
    },
    onChange: ({ changedCategories = [], changedPreferences = {} } = {}) => {
      emitConsentChange();
      const changedOptionalCategories = new Set([
        ...changedCategories,
        ...Object.keys(changedPreferences),
      ]);
      const optionalCategoryChanged = Array.from(categoryNames).some((name) =>
        changedOptionalCategories.has(name),
      );

      // Reload after an optional choice changes so scripts stop and the server
      // can clear any rejected HttpOnly convenience cookies.
      if (optionalCategoryChanged) window.location.reload();
    },
  });

  document.querySelectorAll("[data-szlg-cookie-settings]").forEach((button) => {
    button.hidden = false;
    button.addEventListener("click", (event) => {
      event.preventDefault();
      publicApi.showPreferences();
    });
  });
})();
