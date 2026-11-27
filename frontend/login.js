const form = document.getElementById("login-form");
const errorEl = document.getElementById("login-error");
const btn = document.getElementById("login-btn");

form?.addEventListener("submit", async (e) => {
  e.preventDefault();
  errorEl.style.display = "none";
  btn.disabled = true;
  btn.textContent = "Signing in…";

  const username = document.getElementById("username").value.trim();
  const password = document.getElementById("password").value;

  try {
    const res = await fetch("/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });

    if (res.ok) {
      window.location.href = "/";
    } else {
      const data = await res.json();
      errorEl.textContent = data.detail || "Invalid username or password.";
      errorEl.style.display = "block";
      btn.disabled = false;
      btn.textContent = "Sign in";
    }
  } catch {
    errorEl.textContent = "Could not reach the server. Is Spoolify running?";
    errorEl.style.display = "block";
    btn.disabled = false;
    btn.textContent = "Sign in";
  }
});

// Persist dark mode preference
if (localStorage.getItem("theme") === "dark") document.body.classList.add("dark-mode");
