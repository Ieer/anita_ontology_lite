document.addEventListener("click", event => {
    const button = event.target.closest("[data-password-toggle]");
    if (!button) return;
    const input = document.getElementById(button.dataset.passwordToggle);
    const reveal = input.type === "password";
    input.type = reveal ? "text" : "password";
    button.textContent = reveal ? "隐藏" : "显示";
    button.setAttribute("aria-label", `${reveal ? "隐藏" : "显示"}${input.id === "new-password" ? "新密码" : "密码"}`);
    button.setAttribute("aria-pressed", String(reveal));
});
