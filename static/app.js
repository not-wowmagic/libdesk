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
  // Per-dialog open state: the element that opened it (focus returns there
  // on close), a snapshot of form values at open (the dirty baseline), and
  // whether the form was submitted (a submit is never a discard).
  const dialogState = new WeakMap();
  const DISCARD_MESSAGE = "Discard your changes and close this dialog?";

  const snapshotForm = (dialog) => {
    const form = dialog.querySelector("form");
    if (!form) return [];
    return Array.from(form.elements)
      .filter((el) => el.name)
      .map((el) => {
        if (el.type === "checkbox" || el.type === "radio") {
          return el.checked ? "1" : "0";
        }
        if (el.tagName === "SELECT" && el.multiple) {
          return Array.from(el.selectedOptions)
            .map((option) => option.value)
            .join(",");
        }
        return el.value;
      });
  };

  const isDirty = (dialog) => {
    const state = dialogState.get(dialog);
    if (!state || state.submitted || !state.snapshot) return false;
    const current = snapshotForm(dialog);
    return (
      current.length !== state.snapshot.length ||
      current.some((value, index) => value !== state.snapshot[index])
    );
  };

  // The element that would have opened this dialog, for opens with no
  // trigger (deep links). Catalog and member edit fall back to the row
  // button named by ?edit=.
  const fallbackTrigger = (dialog) => {
    if (dialog.id === "add-book-dialog") {
      return (
        document.getElementById("add-book") ||
        document.querySelector('[data-open-dialog="add-book-dialog"]')
      );
    }
    if (dialog.id === "edit-book-dialog") {
      const id = new URLSearchParams(window.location.search).get("edit");
      return id
        ? document.querySelector(`[data-edit-book][data-id="${id}"]`)
        : null;
    }
    if (dialog.id === "add-member-dialog") {
      return document.querySelector('[data-open-dialog="add-member-dialog"]');
    }
    if (dialog.id === "edit-member-dialog") {
      const id = new URLSearchParams(window.location.search).get("edit");
      return id
        ? document.querySelector(`[data-edit-member][data-id="${id}"]`)
        : null;
    }
    return null;
  };

  // Remove the open-on-load markers (?edit=, #add-book, #add-member)
  // without reloading or scrolling; every other part of the URL is preserved.
  const stripDeepLinks = () => {
    const url = new URL(window.location.href);
    let changed = false;
    if (url.hash === "#add-book" || url.hash === "#add-member") {
      url.hash = "";
      changed = true;
    }
    if (url.searchParams.has("edit")) {
      url.searchParams.delete("edit");
      changed = true;
    }
    if (changed) {
      history.replaceState(null, "", url.pathname + url.search + url.hash);
    }
  };

  // Focus the opener again; with no identifiable opener, land on the page
  // heading (given tabindex -1 here only) so keyboard users reorient at
  // the top of the content instead of losing focus to the top of the page.
  const restoreTriggerFocus = (dialog, state) => {
    let target =
      state && state.trigger && state.trigger.isConnected
        ? state.trigger
        : null;
    if (!target) target = fallbackTrigger(dialog);
    if (target) {
      target.focus({ preventScroll: true });
      return;
    }
    const heading = document.querySelector("h1");
    if (heading) {
      if (!heading.hasAttribute("tabindex")) {
        heading.setAttribute("tabindex", "-1");
      }
      heading.focus({ preventScroll: true });
    }
  };

  const finishClose = (dialog) => {
    const state = dialogState.get(dialog);
    if (!state || state.finished) return;
    state.finished = true;
    // An accepted discard clears the form so the discarded values do not
    // resurface as the clean baseline the next time this dialog opens.
    if (state.discarded) {
      const form = dialog.querySelector("form");
      if (form) form.reset();
    }
    // Restore focus before stripping: the edit-book fallback reads ?edit=.
    restoreTriggerFocus(dialog, state);
    stripDeepLinks();
  };

  const openDialog = (dialog, trigger) => {
    if (!dialog) return;
    const opener =
      (trigger && trigger.isConnected ? trigger : null) ||
      fallbackTrigger(dialog);
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    } else {
      dialog.setAttribute("open", "");
    }
    // Snapshot after the caller has populated edit forms, so their
    // prefilled values are the clean baseline.
    dialogState.set(dialog, {
      trigger: opener,
      snapshot: snapshotForm(dialog),
      submitted: false,
      discarded: false,
      finished: false,
    });
    const firstField = dialog.querySelector(
      'input:not([type="hidden"]), select, textarea'
    );
    if (firstField) {
      window.setTimeout(() => firstField.focus(), 40);
    }
  };

  // The actual close, with no dirty check; finishClose runs via the
  // dialog "close" event (or directly for the attribute fallback).
  const closeDialogNow = (dialog) => {
    if (!dialog || !dialog.open) return;
    if (typeof dialog.close === "function") {
      dialog.close();
    } else {
      dialog.removeAttribute("open");
      finishClose(dialog);
    }
  };

  // The one close path for X/Cancel, backdrop, and Esc fallbacks: a dirty
  // form asks first, and declining leaves the dialog and its values intact.
  const requestClose = (dialog) => {
    if (!dialog || !dialog.open) return;
    if (isDirty(dialog)) {
      if (!window.confirm(DISCARD_MESSAGE)) return;
      const state = dialogState.get(dialog);
      if (state) state.discarded = true;
    }
    closeDialogNow(dialog);
  };

  document.querySelectorAll("[data-open-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
      openDialog(document.getElementById(button.dataset.openDialog), button);
    });
  });

  document.querySelectorAll("[data-close-dialog]").forEach((button) => {
    button.addEventListener("click", () => {
      requestClose(button.closest("dialog"));
    });
  });

  document.querySelectorAll("dialog").forEach((dialog) => {
    dialog.addEventListener("click", (event) => {
      if (event.target === dialog) {
        requestClose(dialog);
      }
    });
    // Native Esc: ask before discarding; accepting lets the close proceed
    // and the "close" listener below restores focus and strips deep links.
    dialog.addEventListener("cancel", (event) => {
      if (!isDirty(dialog)) return;
      if (!window.confirm(DISCARD_MESSAGE)) {
        event.preventDefault();
        return;
      }
      const state = dialogState.get(dialog);
      if (state) state.discarded = true;
    });
    dialog.addEventListener("close", () => finishClose(dialog));
    dialog.addEventListener("submit", () => {
      const state = dialogState.get(dialog);
      if (state) state.submitted = true;
    });
  });

  /* Deep link to the add-book dialog. */
  if (window.location.hash === "#add-book") {
    const addBookDialog = document.getElementById("add-book-dialog");
    if (addBookDialog) {
      window.setTimeout(() => openDialog(addBookDialog), 120);
    }
  }

  /* Deep link to the add-member dialog (same mechanism as #add-book). */
  if (window.location.hash === "#add-member") {
    const addMemberDialog = document.getElementById("add-member-dialog");
    if (addMemberDialog) {
      window.setTimeout(() => openDialog(addMemberDialog), 120);
    }
  }

  /* Deep link to an edit dialog: /catalog?edit=12 or /members?edit=12 */
  const editParam = new URLSearchParams(window.location.search).get("edit");
  if (editParam && /^\d+$/.test(editParam)) {
    const editButton =
      document.querySelector(`[data-edit-book][data-id="${editParam}"]`) ||
      document.querySelector(`[data-edit-member][data-id="${editParam}"]`);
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
      /* Preserved values win only for the record they were typed for. */
      if (editBookForm.dataset.preservedId === button.dataset.id) {
        editBookForm.removeAttribute("data-preserved-id");
      } else {
        editBookForm.removeAttribute("data-preserved-id");
        editBookForm.querySelectorAll("[aria-invalid]").forEach((field) => {
          field.removeAttribute("aria-invalid");
          field.removeAttribute("aria-describedby");
        });
        document.getElementById("edit-book-error")?.remove();
        editBookForm.querySelector('[name="title"]').value = button.dataset.title || "";
        editBookForm.querySelector('[name="author"]').value = button.dataset.author || "";
        editBookForm.querySelector('[name="isbn"]').value = button.dataset.isbn || "";
        editBookForm.querySelector('[name="category"]').value = button.dataset.category || "";
      }
      openDialog(document.getElementById("edit-book-dialog"));
    });
  });

  /* Member edit dialog ----------------------------------------------------- */
  const editMemberForm = document.getElementById("edit-member-form");
  document.querySelectorAll("[data-edit-member]").forEach((button) => {
    button.addEventListener("click", () => {
      if (!editMemberForm) return;
      editMemberForm.action = button.dataset.action;
      /* Preserved values win only for the record they were typed for. */
      if (editMemberForm.dataset.preservedId === button.dataset.id) {
        editMemberForm.removeAttribute("data-preserved-id");
      } else {
        editMemberForm.removeAttribute("data-preserved-id");
        editMemberForm.querySelectorAll("[aria-invalid]").forEach((field) => {
          field.removeAttribute("aria-invalid");
          field.removeAttribute("aria-describedby");
        });
        document.getElementById("edit-member-error")?.remove();
        editMemberForm.querySelector('[name="name"]').value = button.dataset.name || "";
        editMemberForm.querySelector('[name="course"]').value = button.dataset.course || "";
        editMemberForm.querySelector('[name="year_level"]').value = button.dataset.year || "1";
      }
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
      // Modal dialogs handle Esc natively (the "cancel" listener above);
      // this covers only the attribute-open fallback.
      document.querySelectorAll("dialog[open]").forEach((dialog) => {
        if (!dialog.matches(":modal")) requestClose(dialog);
      });
      closeSidebar();
    }
  });
})();
