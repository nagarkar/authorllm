// Phone typing (author's ask 2026-11-21): while a text box has focus on a
// narrow screen, the band (header) folds away, the box's top edge is pinned
// to the top of what is visible above the keyboard, and the box fills that
// space but for room for the buttons under it. It stays there as the
// keyboard opens and as the text grows; leaving the box restores the page.
const NARROW = "(max-width: 820px)";
// px kept under the box for its buttons. 64 left the button row half under
// the browser's own bar above the keyboard, and a tap on Apply never
// reached the page (owner, 2026-11-28: "I'm not able to apply this form").
const ROOM_BELOW = 132;
let active: HTMLTextAreaElement | null = null;
let release = 0;

// Only a real change of the space above the keyboard (the keyboard opening
// or closing) refits the box. The browser's own toolbar folding and
// unfolding as the page scrolls also resizes the visual viewport; answering
// that with a scroll folded the toolbar again, which resized it again, and
// the page shook up and down without end (owner, 2026-11-28, on a long
// paragraph in the lint step: "the page just vibrates up and down ... and
// does not allow me to edit anything").
const REFIT = 120; // px: a keyboard, not a toolbar
let fitted = 0;

function fit(force = false) {
  if (!active) return;
  const vv = window.visualViewport;
  const height = vv ? vv.height : window.innerHeight;
  if (!force && Math.abs(height - fitted) < REFIT) return;
  fitted = height;
  const top = vv ? vv.offsetTop : 0;
  active.style.height = `${Math.max(120, height - ROOM_BELOW - 12)}px`;
  const off = active.getBoundingClientRect().top - top - 6;
  if (Math.abs(off) > 8) window.scrollBy(0, off);
}

export function installTypingFocus() {
  const root = document.documentElement;
  document.addEventListener("focusin", e => {
    const t = e.target;
    if (!(t instanceof HTMLTextAreaElement) || !window.matchMedia(NARROW).matches) return;
    window.clearTimeout(release);
    if (active && active !== t) active.style.height = "";
    active = t;
    root.classList.add("typing");
    fit(true);
    // iOS opens the keyboard after focus and scrolls on its own; settle after it.
    window.setTimeout(() => fit(true), 350);
  });
  document.addEventListener("focusout", e => {
    if (e.target !== active) return;
    // Hold the layout a moment so a tap on Save lands where the finger was.
    release = window.setTimeout(() => {
      if (document.activeElement === active) return;
      if (active) active.style.height = "";
      active = null;
      fitted = 0;
      root.classList.remove("typing");
    }, 400);
  });
  window.visualViewport?.addEventListener("resize", () => fit());
}
