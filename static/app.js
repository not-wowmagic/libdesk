/* LibDesk interaction layer: sidebar, dialogs, table actions, toasts. */
(() => {
  "use strict";

  const body = document.body;

  /* Sidebar --------------------------------------------------------------- */
  const sidebarToggles = document.querySelectorAll("[data-sidebar-toggle]");

  const setSidebar = (open) => {
    body.classList.toggle("sidebar-open", open);
    sidebarToggles.forEach((button) => {
      button.setAttribute("aria-expanded", String(open));
    });
  };
  const openSidebar = () => setSidebar(true);
  const closeSidebar = () => setSidebar(false);

  sidebarToggles.forEach((button) => {
    button.addEventListener("click", () => {
      setSidebar(!body.classList.contains("sidebar-open"));
    });
  });

  document.querySelectorAll("[data-sidebar-close], .sidebar-nav a").forEach((el) => {
    el.addEventListener("click", closeSidebar);
  });

  /* Dialogs --------------------------------------------------------------- */
  const openDialog = (dialog) => {
    if (!dialog) return;
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    } else {
      dialog.setAttribute("open", "");
    }
    const firstField = dialog.querySelector(
      'input:not([type="hidden"]), select, textarea'
    );
    if (firstField) {
      window.setTimeout(() => firstField.focus(), 40);
    }
  };

  const closeDialog = (dialog) => {
    if (!dialog) return;
    if (typeof dialog.close === "function") {
      dialog.close();
    } else {
      dialog.removeAttribute("open");
    }
  };

  document.querySelectorAll("[data-open-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
      openDialog(document.getElementById(button.dataset.openDialog));
    });
  });

  document.querySelectorAll("[data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
      closeDialog(button.closest("dialog"));
    });
  });

  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        closeDialog(dialog);
      }
    });
  });

  /* Deep link to the add-book dialog. */
  if (window.location.hash === "#add-book") {
    const addBookDialog = document.getElementById("add-book-dialog");
    if (addBookDialog) {
      window.setTimeout(() => openDialog(addBookDialog), 120);
    }
  }

  /* Deep link to a catalog edit dialog: /catalog?edit=12 */
  const editParam = new URLSearchParams(window.location.search).get("edit");
  if (editParam) {
    const editButton = document.querySelector(
      `[data-edit-book][data-id="${editParam}"]`
    );
    if (editButton) {
      window.setTimeout(() => editButton.click(), 120);
    }
  }

  /* Book edit dialog ------------------------------------------------------- */
  const editBookForm = document.getElementById("edit-book-form");
  document.querySelectorAll("[data-edit-book]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!editBookForm) return;
      editBookForm.action = button.dataset.action;
      editBookForm.querySelector('[name="title"]').value = button.dataset.title || "";
      editBookForm.querySelector('[name="author"]').value = button.dataset.author || "";
      editBookForm.querySelector('[name="isbn"]').value = button.dataset.isbn || "";
      editBookForm.querySelector('[name="category"]').value = button.dataset.category || "";
      openDialog(document.getElementById("edit-book-dialog"));
    });
  });

  /* Member edit dialog ----------------------------------------------------- */
  const editMemberForm = document.getElementById("edit-member-form");
  document.querySelectorAll("[data-edit-member]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!editMemberForm) return;
      editMemberForm.action = button.dataset.action;
      editMemberForm.querySelector('[name="name"]').value = button.dataset.name || "";
      editMemberForm.querySelector('[name="course"]').value = button.dataset.course || "";
      editMemberForm.querySelector('[name="year_level"]').value = button.dataset.year || "1";
      openDialog(document.getElementById("edit-member-dialog"));
    });
  });

  /* Destructive confirmations --------------------------------------------- */
  document.querySelectorAll("form[data-confirm]").forEach((form) => {
    form.addEventListener("submit", (event) => {
      if (!window.confirm(form.dataset.confirm)) {
        event.preventDefault();
      }
    });
  });

  /* Toasts ---------------------------------------------------------------- */
  // Error toasts (role="alert") stay until dismissed by the user; other
  // toasts auto-dismiss but pause while hovered or focused.
  const TOAST_AUTO_DISMISS_MS = 6500;
  const toastTimers = new Map();

  const dismissToast = (toast) => {
    if (!toast || toast.dataset.dismissing === "true") return;
    toast.dataset.dismissing = "true";
    const state = toastTimers.get(toast);
    if (state) {
      if (state.timer !== null) window.clearTimeout(state.timer);
      state.timer = null;
      toastTimers.delete(toast);
    }
    toast.style.opacity = "0";
    toast.style.transform = "translateY(-4px)";
    window.setTimeout(() => toast.remove(), 160);
  };

  document.querySelectorAll("[data-dismiss-toast]").forEach((button) => {
    button.addEventListener("click", () => dismissToast(button.closest(".toast")));
  });

  document.querySelectorAll(".toast").forEach((toast) => {
    if (toast.classList.contains("error") || toast.getAttribute("role") === "alert") {
      return;
    }
    const state = {
      timer: null,
      remaining: TOAST_AUTO_DISMISS_MS,
      startedAt: 0,
      hover: false,
      focus: false,
    };
    toastTimers.set(toast, state);

    const start = () => {
      if (toast.dataset.dismissing === "true") return;
      if (state.timer !== null || state.hover || state.focus) {
        return;
      }
      if (state.remaining <= 0) {
        dismissToast(toast);
        return;
      }
      state.startedAt = Date.now();
      state.timer = window.setTimeout(() => dismissToast(toast), state.remaining);
    };
    const pause = (kind) => {
      state[kind] = true;
      if (state.timer !== null) {
        window.clearTimeout(state.timer);
        state.timer = null;
        state.remaining = Math.max(0, state.remaining - (Date.now() - state.startedAt));
      }
    };
    const resume = (kind) => {
      state[kind] = false;
      start();
    };

    toast.addEventListener("mouseenter", () => pause("hover"));
    toast.addEventListener("mouseleave", () => resume("hover"));
    toast.addEventListener("focusin", () => pause("focus"));
    toast.addEventListener("focusout", (event) => {
      if (!toast.contains(event.relatedTarget)) resume("focus");
    });
    start();
  });

  /* Submit pending -------------------------------------------------------- */
  // One delegated handler for POST forms: mark the submitter as pending so
  // a slow response cannot take a second submission. GET forms are excluded.
  // Runs in the bubble phase at document level (after per-form handlers such
  // as data-confirm), so a cancelled confirmation never enters pending.
  const pendingSubmitters = new Set();

  const restoreSubmitter = (submitter) => {
    if (!submitter || submitter.dataset.pendingLabel === undefined) return;
    submitter.innerHTML = submitter.dataset.pendingLabel;
    delete submitter.dataset.pendingLabel;
    submitter.disabled = false;
    if (submitter.form) delete submitter.form.dataset.pending;
  };

  document.addEventListener("submit", (event) => {
    const form = event.target;
    if (!(form instanceof HTMLFormElement)) return;
    if ((form.getAttribute("method") || "get").toLowerCase() !== "post") return;
    if (event.defaultPrevented) return;
    if (form.dataset.pending === "true") {
      event.preventDefault();
      return;
    }
    form.dataset.pending = "true";
    const submitter =
      event.submitter || form.querySelector('button[type="submit"]');
    if (!submitter) return;
    submitter.dataset.pendingLabel = submitter.innerHTML;
    submitter.disabled = true;
    // Icon-only submitters (e.g. row actions) keep their icon; the disabled
    // state alone signals pending. Text buttons swap to a Working... label.
    if (submitter.textContent.trim()) {
      submitter.textContent = "Working...";
    }
    pendingSubmitters.add(submitter);
  });

  // Back/forward cache: a restored page must not keep a pending button.
  window.addEventListener("pageshow", () => {
    pendingSubmitters.forEach(restoreSubmitter);
    pendingSubmitters.clear();
    document
      .querySelectorAll('form[data-pending="true"]')
      .forEach((form) => delete form.dataset.pending);
  });

  /* Login helpers --------------------------------------------------------- */
  document.querySelectorAll("[data-fill-username]").forEach((button) => {
    button.addEventListener("click", () => {
      const username = document.getElementById("username");
      const password = document.getElementById("password");
      if (username) username.value = button.dataset.fillUsername || "";
      if (password) password.value = button.dataset.fillPassword || "";
      if (password) password.focus();
    });
  });

  document.querySelectorAll("[data-toggle-password]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = button.closest(".password-wrap")?.querySelector("input");
      if (!input) return;
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      button.setAttribute("aria-label", show ? "Hide password" : "Show password");
      input.focus();
    });
  });

  /* Keyboard -------------------------------------------------------------- */
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      closeSidebar();
    }
  });
})();
