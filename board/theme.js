(function () {
  "use strict";

  const STORAGE_KEY = "rapira-theme";
  const THEMES = {
    "rapira-light": { scheme: "light", bg: "#ffffff" },
    "rapira-dark": { scheme: "dark", bg: "#141820" },
    "tokyo-night": { scheme: "dark", bg: "#1a1b26" },
    "catppuccin-mocha": { scheme: "dark", bg: "#1e1e2e" },
    "catppuccin-latte": { scheme: "light", bg: "#eff1f5" },
    "gruvbox": { scheme: "dark", bg: "#282828" },
    "nord": { scheme: "dark", bg: "#2e3440" },
    "kanagawa": { scheme: "dark", bg: "#1f1f28" },
    "rose-pine": { scheme: "dark", bg: "#191724" },
    "flexoki-light": { scheme: "light", bg: "#fffcf0" },
  };

  const root = document.documentElement;
  const metaTheme = document.getElementById("meta-theme-color");
  const toggleBtn = document.getElementById("theme-toggle");
  const popover = document.getElementById("theme-popover");
  const wrap = document.getElementById("theme-menu-wrap");
  const mobileBtn = document.getElementById("mobile-nav-toggle");
  const mobileDrawer = document.getElementById("mobile-nav-drawer");
  const mediaDark = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  const reducedMotion = window.matchMedia ? window.matchMedia("(prefers-reduced-motion: reduce)") : null;

  function notifyTheme(themeId, scheme) {
    document.dispatchEvent(new CustomEvent("rapira:themechange", { detail: { theme: themeId, scheme } }));
  }

  if (mobileBtn && mobileDrawer) {
    mobileBtn.addEventListener("click", function (e) {
      e.stopPropagation();
      const open = mobileDrawer.hidden;
      mobileDrawer.hidden = !open;
      mobileBtn.setAttribute("aria-expanded", open ? "true" : "false");
    });
    document.addEventListener("click", function (e) {
      if (!mobileDrawer.hidden && !mobileDrawer.contains(e.target) && !mobileBtn.contains(e.target)) {
        mobileDrawer.hidden = true;
        mobileBtn.setAttribute("aria-expanded", "false");
      }
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && !mobileDrawer.hidden) {
        mobileDrawer.hidden = true;
        mobileBtn.setAttribute("aria-expanded", "false");
        mobileBtn.focus();
      }
    });
  }

  if (!toggleBtn || !popover || !wrap) return;

  const optionBtns = Array.from(popover.querySelectorAll("[data-theme-pick]"));
  let committedPref = readPref();
  let isOpen = false;

  function readPref() {
    try {
      const saved = localStorage.getItem(STORAGE_KEY);
      if (saved && THEMES[saved]) return saved;
    } catch (_) {}
    return "system";
  }

  function resolveTheme(pref) {
    if (pref && THEMES[pref]) return pref;
    return mediaDark && mediaDark.matches ? "rapira-dark" : "rapira-light";
  }

  function applyImmediate(themeId) {
    const meta = THEMES[themeId] || THEMES["rapira-light"];
    root.classList.add("no-theme-transition");
    root.dataset.theme = themeId;
    root.dataset.scheme = meta.scheme;
    if (metaTheme) metaTheme.setAttribute("content", meta.bg);
    notifyTheme(themeId, meta.scheme);
    requestAnimationFrame(function () {
      requestAnimationFrame(function () {
        root.classList.remove("no-theme-transition");
      });
    });
  }

  function commitTheme(pref, animate) {
    committedPref = pref && THEMES[pref] ? pref : "system";
    try {
      if (committedPref === "system") localStorage.removeItem(STORAGE_KEY);
      else localStorage.setItem(STORAGE_KEY, committedPref);
    } catch (_) {}

    const target = resolveTheme(committedPref);
    const shouldWipe = animate && document.startViewTransition && !(reducedMotion && reducedMotion.matches) && root.dataset.theme !== target;

    if (shouldWipe) {
      document.startViewTransition(function () {
        const meta = THEMES[target];
        root.dataset.theme = target;
        root.dataset.scheme = meta.scheme;
        if (metaTheme) metaTheme.setAttribute("content", meta.bg);
        notifyTheme(target, meta.scheme);
      });
    } else {
      applyImmediate(target);
    }
    syncSelection();
  }

  function syncSelection() {
    const activeTheme = resolveTheme(committedPref);
    optionBtns.forEach(function (btn) {
      const pick = btn.dataset.themePick;
      const isActive = pick === "system" ? committedPref === "system" : committedPref === pick || (committedPref === "system" && pick === activeTheme);
      btn.classList.toggle("is-active", isActive);
      if (btn.getAttribute("role") === "option") {
        btn.setAttribute("aria-selected", pick === activeTheme ? "true" : "false");
      }
    });
  }

  function openPopover() {
    if (isOpen) return;
    isOpen = true;
    popover.hidden = false;
    toggleBtn.setAttribute("aria-expanded", "true");
    syncSelection();
    const active = popover.querySelector('.theme-option[aria-selected="true"]') || popover.querySelector(".theme-option");
    if (active) active.focus();
  }

  function closePopover(restore) {
    if (!isOpen) return;
    isOpen = false;
    popover.hidden = true;
    toggleBtn.setAttribute("aria-expanded", "false");
    if (restore) {
      const target = resolveTheme(committedPref);
      if (root.dataset.theme !== target) applyImmediate(target);
    }
  }

  toggleBtn.addEventListener("click", function (e) {
    e.stopPropagation();
    if (isOpen) closePopover(true);
    else openPopover();
  });

  optionBtns.forEach(function (btn) {
    const pick = btn.dataset.themePick;
    btn.addEventListener("mouseenter", function () {
      if (!isOpen) return;
      applyImmediate(resolveTheme(pick));
    });
    btn.addEventListener("focus", function () {
      if (!isOpen) return;
      applyImmediate(resolveTheme(pick));
    });
    btn.addEventListener("click", function () {
      commitTheme(pick, true);
      closePopover(false);
      toggleBtn.focus();
    });
  });

  popover.addEventListener("mouseleave", function () {
    if (!isOpen) return;
    applyImmediate(resolveTheme(committedPref));
  });

  popover.addEventListener("keydown", function (e) {
    const gridBtns = Array.from(popover.querySelectorAll(".theme-option"));
    const idx = gridBtns.indexOf(document.activeElement);
    if (e.key === "Escape") {
      e.preventDefault();
      closePopover(true);
      toggleBtn.focus();
      return;
    }
    if (idx === -1) return;
    let next = -1;
    if (e.key === "ArrowRight") next = (idx + 1) % gridBtns.length;
    else if (e.key === "ArrowLeft") next = (idx - 1 + gridBtns.length) % gridBtns.length;
    else if (e.key === "ArrowDown") next = (idx + 2) % gridBtns.length;
    else if (e.key === "ArrowUp") next = (idx - 2 + gridBtns.length) % gridBtns.length;
    if (next !== -1) {
      e.preventDefault();
      gridBtns[next].focus();
    }
  });

  document.addEventListener("click", function (e) {
    if (isOpen && !wrap.contains(e.target)) closePopover(true);
  });

  document.addEventListener("keydown", function (e) {
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    const tag = e.target && e.target.tagName;
    if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (e.target && e.target.isContentEditable)) return;
    if (e.key === "t" || e.key === "T") {
      e.preventDefault();
      if (isOpen) {
        closePopover(true);
        toggleBtn.focus();
      } else {
        openPopover();
      }
    }
  });

  if (mediaDark && mediaDark.addEventListener) {
    mediaDark.addEventListener("change", function () {
      if (committedPref === "system") {
        applyImmediate(resolveTheme("system"));
        syncSelection();
      }
    });
  }

  syncSelection();
})();
