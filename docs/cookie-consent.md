# SZLG+ cookie and analytics consent integration

The shared SZLG+ consent UI is built on the MIT-licensed `vanilla-cookieconsent` 3.3.0 bundle in `static/vendor/cookieconsent/3.3.0/`. It uses **opt-in** mode: scripts marked as analytics are not loaded until the user enables them. Necessary authentication/security cookies are not managed or deleted by this client-side CMP.

## Domains and stored choices

`static/js/szlg-consent.js` selects a first-party consent-cookie scope from an allow-list:

- `szlg.info` — shared by `sso.szlg.info` and other `*.szlg.info` hosts;
- `vbeni.dev` — shared by its subdomains;
- `szlg.studio` — shared by its subdomains.

Each registrable domain has a separate consent record. The record is per browser profile, not per physical device. A leading dot is unnecessary in the `Domain` cookie attribute. Only use the parent-domain scope if every subdomain in that scope is trusted to read the consent record.

Because `szlg.info` shares one cookie across its subdomains, use **app-specific service IDs** (for example `vbeniCloudflare`, `studioVercel`, `studioSpeedInsights`) rather than a generic `analytics` ID. This prevents a choice about one app's analytics provider from silently authorizing another app's different provider. Set `cookieDomain: ""` in `SZLGConsentConfig` if a particular app needs host-only consent instead of the shared parent-domain cookie.

## Add the shared assets to an app

Serve these versioned files from the app itself or from a controlled static host; don't load the CMP from an unpinned third-party CDN:

```html
<link rel="stylesheet" href="/static/vendor/cookieconsent/3.3.0/cookieconsent.css">
<link rel="stylesheet" href="/static/css/szlg-consent.css">
<script defer src="/static/vendor/cookieconsent/3.3.0/cookieconsent.umd.js"></script>
<script defer src="/static/js/szlg-consent.js"></script>
```

The dialog follows the page theme: `szlg-consent.css` reads the SZLG+ colour tokens from `static/css/theme.css` (`--surface`, `--text`, `--muted`, `--border`, `--primary`, `--accent` and so on). An app that defines the same tokens gets its own light and dark colours; without them the dialog uses the light SZLG+ palette.

The wrapper starts only when the page declares an optional category or analytics service. Necessary-only sites don't show a consent prompt. Set `window.SZLGConsentConfig.privacyUrl` to the privacy notice that actually applies to that site; sharing the banner does not make the sites share a controller or privacy policy. To show a settings control after configuring an optional category, add this button/link to a persistent footer or settings area:

```html
<button type="button" class="szlg-cookie-settings" data-szlg-cookie-settings hidden>
  Süti-beállítások
</button>
```

The SSO layouts also configure a `convenience` category for `szlg_prompt_device`. It is optional and off by default. If declined, the server stops reading/setting that browser ID and falls back to account-level prompt frequency. Because the cookie is `HttpOnly`, the browser library cannot delete it; `CookieConsentCleanupMiddleware` removes it on the next request after refusal/revocation.

## Configure optional services

The analytics category starts disabled. List only services actually enabled on that app. For a script-tag integration, include `data-category="analytics"` and the matching `data-service`; use `type="text/plain"` so the browser cannot execute it before consent:

```html
<script>
  window.SZLGConsentConfig = {
    services: {
      vbeniCloudflare: { label: "Cloudflare Web Analytics" }
    }
  };
</script>

<script
  type="text/plain"
  data-category="analytics"
  data-service="vbeniCloudflare"
  data-type="module"
  data-src="https://static.cloudflareinsights.com/beacon.min.js?token=YOUR_SITE_TOKEN">
</script>
```

Replace the placeholder with the site's own Cloudflare token and use the exact snippet/settings issued for that site. The shared component also exposes `window.SZLGConsent.acceptedService(name)` and dispatches a `szlg:consent-change` event. Framework integrations such as Vercel's `<Analytics />` and `<SpeedInsights />` must be mounted only when their corresponding service is accepted; don't render them unconditionally in a root layout. Add only the services used by that app before loading the consent wrapper:

```js
window.SZLGConsentConfig = {
  services: {
    studioVercel: { label: "Vercel Web Analytics" },
    studioSpeedInsights: { label: "Vercel Speed Insights" }
  }
};
```

In a Next.js app, mount the components from a client component after consent:

```tsx
"use client";

import { useEffect, useState } from "react";
import { Analytics } from "@vercel/analytics/next";
import { SpeedInsights } from "@vercel/speed-insights/next";

export function OptionalAnalytics() {
  const [choices, setChoices] = useState({ vercel: false, speedInsights: false });

  useEffect(() => {
    const update = () => {
      setChoices({
        vercel: window.SZLGConsent?.acceptedService("studioVercel") === true,
        speedInsights: window.SZLGConsent?.acceptedService("studioSpeedInsights") === true
      });
    };
    update();
    document.addEventListener("szlg:consent-change", update);
    return () => document.removeEventListener("szlg:consent-change", update);
  }, []);

  return <>{choices.vercel && <Analytics />}{choices.speedInsights && <SpeedInsights />}</>;
}
```

The CMP can clear cookies only when the app declares their exact names and scopes in the corresponding service's `cookies` configuration. Cloudflare Web Analytics and Vercel Web Analytics are documented as cookieless; the primary control for them is preventing their scripts/events from running before opt-in. Do not try to disable Cloudflare security/challenge cookies such as `cf_clearance` or `__cf_bm` through the analytics category.

If the purposes, providers, or information shown in the banner change, increment `revision` in `static/js/szlg-consent.js` so affected visitors are asked again. Keep each domain's `SZLGConsentConfig` limited to services that are actually deployed there.

## Cloudflare automatic injection

Cloudflare can inject Web Analytics at the edge, outside the app's HTML templates. A page-level consent script cannot reliably stop a script that Cloudflare has already inserted into the response. In Cloudflare **Web Analytics → Manage site**, turn off automatic injection (or switch to manual snippet installation), then add the site's manual snippet using the gated pattern above. Keep Cloudflare security/challenge features separate; those are not analytics.

## Current repository status

The SZLG+ Django templates do not currently contain Cloudflare or Vercel analytics scripts. The auth, dashboard, and public portal layouts show the prompt for the optional `szlg_prompt_device` convenience setting, but do not offer analytics choices unless an analytics service is actually configured. The live `vbeni.dev` response currently contains an edge-injected Cloudflare Web Analytics beacon, and `szlg.studio` renders Vercel Analytics/Speed Insights components; their app source/configuration must be updated for the gated integrations to take effect.
