// Tabs, copy buttons and the before/after slider. Without JavaScript every panel and full image is shown.
(() => {
  "use strict";
  document.documentElement.classList.add("js");

  // ---- tabs
  for (const list of document.querySelectorAll('[role="tablist"]')) {
    const tabs = [...list.querySelectorAll('[role="tab"]')];
    const select = (tab, focus) => {
      for (const t of tabs) {
        const on = t === tab;
        t.setAttribute("aria-selected", String(on));
        t.tabIndex = on ? 0 : -1;
        document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
      }
      if (focus) tab.focus();
    };
    list.addEventListener("click", (e) => {
      const tab = e.target.closest('[role="tab"]');
      if (tab) select(tab, false);
    });
    list.addEventListener("keydown", (e) => {
      const step = { ArrowRight: 1, ArrowLeft: -1 }[e.key];
      if (!step) return;
      e.preventDefault();
      select(tabs[(tabs.indexOf(document.activeElement) + step + tabs.length) % tabs.length], true);
    });
    select(tabs[0], false);
  }

  // ---- copy buttons
  for (const box of document.querySelectorAll(".copy")) {
    const pre = box.querySelector("pre");
    const button = document.createElement("button");
    button.type = "button";
    button.textContent = "Copy";
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(pre.textContent.trim());
        button.textContent = "Copied";
      } catch {
        getSelection().selectAllChildren(pre);
        button.textContent = "Selected";
      }
      setTimeout(() => { button.textContent = "Copy"; }, 1600);
    });
    box.append(button);
  }

  // ---- before/after: both states are regions of one demo image, given as "x y" + "w h" in image pixels;
  // data-narrow="dx w" is a tighter crop for small screens
  const make = (tag, cls) => Object.assign(document.createElement(tag), { className: cls });
  for (const fig of document.querySelectorAll(".cmp[data-crop]")) {
    const img = fig.querySelector("img");
    const [fullWidth, h] = fig.dataset.crop.split(" ").map(Number);
    const narrow = fig.dataset.narrow && matchMedia("(max-width: 600px)").matches;
    const [dx, w] = narrow ? fig.dataset.narrow.split(" ").map(Number) : [0, fullWidth];
    const layer = (at) => {
      const [x0, y] = at.split(" ").map(Number);
      const x = x0 + dx;
      const div = make("div", "layer");
      const copy = img.cloneNode();
      copy.alt = "";
      copy.style.width = `${(img.getAttribute("width") / w) * 100}%`;
      copy.style.left = `${(-x / w) * 100}%`;
      copy.style.top = `${(-y / h) * 100}%`;
      div.append(copy);
      return div;
    };
    const stage = make("div", "stage");
    stage.style.aspectRatio = `${w} / ${h}`;
    stage.setAttribute("role", "img");
    stage.setAttribute("aria-label", img.alt);
    const before = layer(fig.dataset.before);
    const after = layer(fig.dataset.after);
    const cut = make("div", "cut");
    const tags = make("div", "tags");
    tags.append(
      Object.assign(make("span", "b"), { textContent: "BEFORE" }),
      Object.assign(make("span", "a"), { textContent: "AFTER" }),
    );
    stage.append(before, after, cut);

    const range = Object.assign(make("input", ""), { type: "range", min: 0, max: 100, step: 0.5 });
    range.setAttribute("aria-label", "Position of the line between before (left) and after (right)");
    const show = (v) => {
      after.style.clipPath = `inset(0 0 0 ${v}%)`;
      cut.style.left = `${v}%`;
      range.value = v;
    };
    range.addEventListener("input", () => show(Number(range.value)));
    const drag = (e) => {
      const r = stage.getBoundingClientRect();
      show(Math.min(100, Math.max(0, ((e.clientX - r.left) / r.width) * 100)));
    };
    stage.addEventListener("pointerdown", (e) => { stage.setPointerCapture(e.pointerId); drag(e); });
    stage.addEventListener("pointermove", (e) => { if (stage.hasPointerCapture(e.pointerId)) drag(e); });

    const ruler = make("div", "ruler");
    ruler.style.setProperty("--tens", w / 25); // 180 DPI: 2.5 px per point
    ruler.setAttribute("aria-hidden", "true");
    img.replaceWith(tags, ruler, stage, range);
    show(Number(fig.dataset.start || 50));
  }
})();
