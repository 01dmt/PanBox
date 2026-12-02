import { useEffect, useLayoutEffect, useRef } from "react";

/** Keyboard navigation for custom button-based tablists. */
export function handleTabListKeyDown(event) {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  const tabs = [...event.currentTarget.querySelectorAll('[role="tab"]')]
    .filter((tab) => !tab.disabled && tab.getAttribute('aria-hidden') !== 'true');
  const current = tabs.indexOf(event.target);
  if (current < 0 || !tabs.length) return;
  let next = current;
  if (event.key === 'Home') next = 0;
  if (event.key === 'End') next = tabs.length - 1;
  if (event.key === 'ArrowLeft') next = (current - 1 + tabs.length) % tabs.length;
  if (event.key === 'ArrowRight') next = (current + 1) % tabs.length;
  event.preventDefault();
  tabs[next].focus();
  tabs[next].click();
}

const FOCUSABLE_SELECTOR = [
  "a[href]",
  "area[href]",
  "button:not([disabled])",
  "input:not([disabled]):not([type=hidden])",
  "select:not([disabled])",
  "textarea:not([disabled])",
  "[contenteditable=\"true\"]",
  "[tabindex]:not([tabindex=\"-1\"])",
].join(",");

/**
 * Give an in-DOM dialog a small, predictable focus lifecycle. This is kept
 * dependency-free so it can be used by both centered modals and mobile
 * drawers: focus enters the dialog, Tab cannot escape it, Escape closes it,
 * and focus returns to the trigger when the dialog disappears.
 */
export function useDialogFocus({ open, dialogRef, onClose }) {
  const returnFocusRef = useRef(null);
  const onCloseRef = useRef(onClose);

  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useLayoutEffect(() => {
    if (!open || !dialogRef.current) return undefined;
    returnFocusRef.current = document.activeElement instanceof HTMLElement
      ? document.activeElement
      : null;
    const dialog = dialogRef.current;
    const focusables = () => [...dialog.querySelectorAll(FOCUSABLE_SELECTOR)]
      .filter((node) => node.getAttribute("aria-hidden") !== "true");
    const first = focusables()[0];
    // A layout effect avoids a frame where focus remains on the page behind
    // the modal. This matters for keyboard users and also prevents the first
    // Tab press from racing the initial focus assignment.
    (first || dialog).focus();

    const inerted = [];
    let node = dialog.closest("[data-modal-overlay]") || dialog;
    while (node && node.parentElement && node.parentElement !== document.body) {
      for (const sibling of [...node.parentElement.children]) {
        if (sibling === node || !(sibling instanceof HTMLElement)) continue;
        inerted.push([sibling, sibling.inert]);
        sibling.inert = true;
      }
      node = node.parentElement;
    }

    const onKeyDown = (event) => {
      if (event.key === "Escape") {
        event.preventDefault();
        onCloseRef.current?.();
        return;
      }
      if (event.key !== "Tab") return;
      const nodes = focusables();
      if (!nodes.length) {
        event.preventDefault();
        dialog.focus();
        return;
      }
      const current = nodes.indexOf(document.activeElement);
      const next = event.shiftKey
        ? (current <= 0 ? nodes.length - 1 : current - 1)
        : (current === nodes.length - 1 ? 0 : current + 1);
      if (current < 0 || current === nodes.length - 1 || current === 0) {
        event.preventDefault();
        nodes[next].focus();
      }
    };
    document.addEventListener("keydown", onKeyDown);
    // Detail dialogs often mount in a loading state and then replace their
    // contents asynchronously. If the dialog itself received the initial
    // focus, move focus to the first actionable control once it appears. Do
    // not steal focus after the user has started interacting inside it.
    const observer = new MutationObserver(() => {
      if (document.activeElement === dialog) {
        focusables()[0]?.focus();
      }
    });
    observer.observe(dialog, { childList: true, subtree: true });
    return () => {
      document.removeEventListener("keydown", onKeyDown);
      observer.disconnect();
      for (const [element, wasInert] of inerted.reverse()) element.inert = wasInert;
      const target = returnFocusRef.current;
      if (target && target.isConnected && typeof target.focus === "function") target.focus();
      returnFocusRef.current = null;
    };
  }, [dialogRef, open]);
}
