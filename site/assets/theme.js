// Switch between light and dark mode. Load it in <head> without defer, so a saved choice applies before the page is drawn.
// Without a choice the page follows the system. All sites on the same domain share the choice.
(() => {
  const root = document.documentElement;
  const system = matchMedia("(prefers-color-scheme: dark)");
  const saved = localStorage.getItem("theme");
  if (saved === "light" || saved === "dark") root.dataset.theme = saved;
  const dark = () => (root.dataset.theme ? root.dataset.theme === "dark" : system.matches);

  // The icon shows the mode that a click turns on.
  const icon = (shape) => `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${shape}</svg>`;
  const sun = icon('<circle cx="12" cy="12" r="4.5"/><path d="M12 2v2M12 20v2M2 12h2M20 12h2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/>');
  const moon = icon('<path d="M20.5 14.2A8.5 8.5 0 0 1 9.8 3.5a8.5 8.5 0 1 0 10.7 10.7z"/>');

  addEventListener("DOMContentLoaded", () => {
    const buttons = [...document.querySelectorAll(".site-head .wrap")].map((head) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "theme";
      head.append(button);
      return button;
    });
    const show = () => buttons.forEach((button) => {
      button.innerHTML = dark() ? sun : moon;
      button.title = dark() ? "Zapnúť svetlý režim" : "Zapnúť tmavý režim";
      button.setAttribute("aria-label", button.title);
    });
    buttons.forEach((button) => button.addEventListener("click", () => {
      root.dataset.theme = dark() ? "light" : "dark";
      localStorage.setItem("theme", root.dataset.theme);
      show();
    }));
    system.addEventListener("change", show);
    show();
  });
})();

// Count the visit in GoatCounter: https://samosprava-v-datach.goatcounter.com
// Their count.js is not used, because it sends the whole query and searches can contain names of people.
// Only the page, the city in the voting site, the referrer without its query, the title and the screen width are sent.
(() => {
  if (location.hostname !== "samosprava-v-datach.github.io" || navigator.webdriver) return;
  // Open any page with #toggle-goatcounter to stop or resume counting of this browser on all sites.
  // The address and the saved value are the same as in count.js, so the link in the GoatCounter settings works.
  const toggle = () => {
    if (location.hash !== "#toggle-goatcounter") return;
    const skip = localStorage.getItem("skipgc") !== "t";
    if (skip) localStorage.setItem("skipgc", "t");
    else localStorage.removeItem("skipgc");
    history.replaceState(null, "", location.pathname + location.search); // a reload must not switch it back
    alert(skip ? "Návštevy z tohto prehliadača sa už nepočítajú." : "Návštevy z tohto prehliadača sa znova počítajú.");
  };
  toggle();
  addEventListener("hashchange", toggle);
  const count = () => {
    if (localStorage.getItem("skipgc") === "t") return;
    const city = new URLSearchParams(location.search).get("city");
    navigator.sendBeacon("https://samosprava-v-datach.goatcounter.com/count?" + new URLSearchParams({
      p: location.pathname.replace(/index\.html$/, "") + (city && /^[a-z-]+$/.test(city) ? `?city=${city}` : ""),
      r: document.referrer.split(/[?#]/)[0],
      t: document.title,
      s: screen.width,
      rnd: Math.random().toString(36).slice(2, 7),
    }));
  };
  // A page opened in a background tab counts when the visitor first looks at it.
  const whenVisible = () => {
    if (document.visibilityState !== "visible") return;
    document.removeEventListener("visibilitychange", whenVisible);
    count();
  };
  addEventListener("DOMContentLoaded", () => {
    document.addEventListener("visibilitychange", whenVisible);
    whenVisible();
  });
})();
