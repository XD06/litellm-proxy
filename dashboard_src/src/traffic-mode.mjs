const boundModes = new WeakSet();

export function bindTrafficModeControls(root, { getMode, setMode }) {
  if (!root || typeof getMode !== "function" || typeof setMode !== "function") return;
  root.querySelectorAll("button[data-traffic-mode]").forEach((button) => {
    if (boundModes.has(button)) return;
    boundModes.add(button);
    button.addEventListener("click", () => {
      const mode = button.dataset.trafficMode;
      if (!mode || getMode() === mode) return;
      setMode(mode);
    });
  });
}
