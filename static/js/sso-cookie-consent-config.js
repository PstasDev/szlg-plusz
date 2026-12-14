(() => {
  const existing = window.SZLGConsentConfig || {};
  window.SZLGConsentConfig = {
    ...existing,
    optionalCategories: {
      ...(existing.optionalCategories || {}),
      convenience: {
        label: "Kényelmi beállítások",
        description:
          "A szlg_prompt_device süti legfeljebb 400 napig megjegyzi ezt a böngészőt, hogy az SZLG+ ritkábban jelenítse meg a jelkulcs beállítására emlékeztető ajánlatot. A bejelentkezés és a jelkulcs használata e süti nélkül is működik; hozzájárulás nélkül az emlékeztető gyakoriságát csak a fiókodhoz kötötten kezeljük.",
      },
    },
  };
})();
