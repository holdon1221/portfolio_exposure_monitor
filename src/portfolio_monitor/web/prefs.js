"use strict";

const PREFS = { theme: ["dark", "light"], currency: ["USD", "KRW"] };

function pref(name) {
  try {
    const saved = localStorage.getItem(`pem-${name}`);
    return PREFS[name].includes(saved) ? saved : PREFS[name][0];
  } catch {
    return PREFS[name][0];
  }
}

function savePref(name, value) {
  try {
    localStorage.setItem(`pem-${name}`, value);
  } catch {
    return;
  }
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
  document.querySelector('meta[name="theme-color"]').content = theme === "light" ? "#ffffff" : "#0e1114";
}

applyTheme(pref("theme"));
