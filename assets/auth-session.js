(function () {
    async function checkSession() {
        if (document.visibilityState !== "visible") return;
        try {
            const response = await fetch("/auth/status", {cache: "no-store"});
            if (response.status === 401 || response.status === 428) {
                window.location.replace(response.status === 428 ? "/account" : "/login");
            } else if (!response.ok) {
                console.error("Session check failed:", response.status);
            }
        } catch (error) {
            console.error("Unable to check session:", error);
        }
    }
    document.addEventListener("visibilitychange", checkSession);
    window.addEventListener("focus", checkSession);
    setInterval(checkSession, 60000);
})();
