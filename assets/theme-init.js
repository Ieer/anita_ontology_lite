(function () {
    const themeKey = "utopia-theme-mode";
    const root = document.documentElement;
    if (root.hasAttribute("data-account-theme")) {
        function readTheme(fallback) {
            try {
                return localStorage.getItem(themeKey) === "dark" ? "dark" : "light";
            } catch {
                return fallback;
            }
        }

        root.dataset.accountTheme = readTheme("light");
        document.addEventListener("DOMContentLoaded", () => {
            const toggle = document.getElementById("account-theme-toggle");
            const icon = toggle.querySelector("img");
            function applyTheme(theme) {
                const dark = theme === "dark";
                root.dataset.accountTheme = dark ? "dark" : "light";
                toggle.title = dark ? "切换为浅色主题" : "切换为深色主题";
                toggle.setAttribute("aria-label", toggle.title);
                icon.src = dark ? "/assets/icons/sun.svg" : "/assets/icons/moon.svg";
            }
            function syncTheme() {
                applyTheme(readTheme(root.dataset.accountTheme));
            }
            toggle.addEventListener("click", () => {
                const theme = root.dataset.accountTheme === "dark" ? "light" : "dark";
                applyTheme(theme);
                try {
                    localStorage.setItem(themeKey, theme);
                } catch {
                    // The current page still supports switching without storage.
                }
            });
            window.addEventListener("pageshow", syncTheme);
            window.addEventListener("storage", event => {
                if (event.key === themeKey || event.key === null) syncTheme();
            });
            syncTheme();
            toggle.disabled = false;
        }, {once: true});
        return;
    }

    function hydrateTheme() {
        const toggle = document.getElementById("theme-toggle");
        const dash = window.dash_clientside;
        if (!toggle || toggle.dataset.themeHydrated || !dash || !dash.set_props) return;
        toggle.dataset.themeHydrated = "true";
        const theme = localStorage.getItem(themeKey) === "dark" ? "dark" : "light";
        dash.set_props("theme-mode", {data: theme});
    }

    const observer = new MutationObserver(hydrateTheme);
    observer.observe(document.documentElement, {childList: true, subtree: true});
    document.addEventListener("DOMContentLoaded", hydrateTheme, {once: true});
    requestAnimationFrame(hydrateTheme);
})();
