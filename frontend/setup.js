const form = document.getElementById("setup-form");
const errorEl = document.getElementById("setup-error");
const btn = document.getElementById("setup-btn");

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  errorEl.style.display = "none";

  const setupToken = document.getElementById("setup-token").value.trim();
  const username = document.getElementById("username").value.trim();
  const password = document.getElementById("password").value;
  const confirm = document.getElementById("confirm").value;

  if (!setupToken) {
    errorEl.textContent = "The setup token is required.";
    errorEl.style.display = "block";
    return;
  }
  if (!username) {
    errorEl.textContent = "Username is required.";
    errorEl.style.display = "block";
    return;
  }
  if (new TextEncoder().encode(password).length > 72) {
    errorEl.textContent = "Password must be at most 72 bytes.";
    errorEl.style.display = "block";
    return;
  }
  if (password !== confirm) {
    errorEl.textContent = "Passwords do not match.";
    errorEl.style.display = "block";
    return;
  }
  if (password.length < 8) {
    errorEl.textContent = "Password must be at least 8 characters.";
    errorEl.style.display = "block";
    return;
  }

  btn.disabled = true;
  btn.textContent = "Creating account…";

  try {
    const res = await fetch("/auth/setup", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password, setup_token: setupToken }),
    });

    if (res.ok) {
      window.location.href = "/";
    } else {
      const data = await res.json();
      errorEl.textContent = data.detail || "Could not create account.";
      errorEl.style.display = "block";
      btn.disabled = false;
      btn.textContent = "Create account";
    }
  } catch {
    errorEl.textContent = "Could not reach the server. Is Spoolify running?";
    errorEl.style.display = "block";
    btn.disabled = false;
    btn.textContent = "Create account";
  }
});

if (localStorage.getItem("theme") === "dark") document.body.classList.add("dark-mode");
