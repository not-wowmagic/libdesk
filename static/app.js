/* LibDesk interaction layer: sidebar, dialogs, table actions, toasts. */
(() => {
  "use strict";

  const body = document.body;

  /* Sidebar --------------------------------------------------------------- */
  const openSidebar = () => body.classList.add("sidebar-open");
  const closeSidebar = () => body.classList.remove("sidebar-open");

  document.querySelectorAll("[data-sidebar-toggle]").forEach((button) => {
    button.addEventListener("click", () => {
      body.classList.toggle("sidebar-open");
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
    const firstField = dialog.querySelector("input, select, textarea");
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
  const dismissToast = (toast) => {
    toast.style.opacity = "0";
    toast.style.transform = "translateY(-4px)";
    window.setTimeout(() => toast.remove(), 160);
  };

  document.querySelectorAll("[data-dismiss-toast]").forEach((button) => {
    button.addEventListener("click", () => dismissToast(button.closest(".toast")));
  });

  document.querySelectorAll(".toast").forEach((toast) => {
    window.setTimeout(() => dismissToast(toast), 6500);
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
