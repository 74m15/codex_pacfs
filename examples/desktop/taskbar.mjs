function drawMandelbrot(canvas) {
  const {width, height} = canvas;
  const context = canvas.getContext("2d");
  const frame = context.createImageData(width, height);
  for (let row = 0; row < height; row++) {
    for (let column = 0; column < width; column++) {
      const x = -2.1 + 2.85 * column / width;
      const y = 2.85 * (row / height - 0.5);
      let real = 0, imaginary = 0, iterations = 0;
      while (real * real + imaginary * imaginary < 4 && iterations < 64) {
        [real, imaginary] = [real * real - imaginary * imaginary + x, 2 * real * imaginary + y];
        iterations++;
      }
      const glow = Math.min(1, Math.log2(iterations) / 5);
      const color = iterations === 64 ? [9, 21, 33] : [30 + 94 * glow, 64 + 173 * glow, 94 + 141 * glow];
      frame.data.set([...color, 255], 4 * (row * width + column));
    }
  }
  context.putImageData(frame, 0, 0);
}

export function desktopTaskbar() {
  const bar = document.querySelector(".desktop-bar");
  const toggle = bar.querySelector("#pacos-menu-toggle");
  const menu = bar.querySelector("#pacos-menu");
  const tasks = bar.querySelector("#pacos-tasks");
  const windowMenu = bar.querySelector("#pacos-window-menu");
  const actions = [...windowMenu.querySelectorAll("button")];
  const clock = bar.querySelector("#pacos-clock");
  const formatTime = new Intl.DateTimeFormat("it-IT", {hour: "2-digit", minute: "2-digit", hourCycle: "h23"});
  const updateClock = () => { clock.textContent = formatTime.format(new Date()); };
  updateClock();
  setInterval(updateClock, 1000);
  drawMandelbrot(toggle.querySelector("canvas"));
  let context;

  function closeContext(restoreFocus = false) {
    if (!context) return;
    const {button} = context;
    context = null;
    windowMenu.hidden = true;
    button.setAttribute("aria-expanded", "false");
    if (restoreFocus && button.isConnected) button.focus();
  }

  function showMenu(open) {
    menu.hidden = !open;
    toggle.setAttribute("aria-expanded", String(open));
    if (open) menu.querySelector("button")?.focus();
  }

  toggle.onclick = () => {
    closeContext();
    showMenu(menu.hidden);
  };
  bar.addEventListener("keydown", event => {
    if (event.key === "Escape" && !menu.hidden) {
      showMenu(false);
      toggle.focus();
    }
  });
  document.addEventListener("pointerdown", ({target}) => {
    if (!menu.hidden && !menu.contains(target) && !toggle.contains(target)) showMenu(false);
    if (context && !windowMenu.contains(target) && !context.button.contains(target)) closeContext();
  });
  addEventListener("resize", () => closeContext(true));
  tasks.addEventListener("scroll", () => closeContext(true));

  function bindLauncher(launcher, action) {
    launcher.onclick = () => {
      showMenu(false);
      action();
    };
  }

  function openContext(button, box, bringForward) {
    closeContext();
    showMenu(false);
    context = {button, box, bringForward};
    actions[0].disabled = box.min;
    actions[1].disabled = !(box.min || box.max);
    actions[2].disabled = box.max;
    windowMenu.setAttribute("aria-label", "Azioni per " + box.title);
    windowMenu.hidden = false;
    const {left, bottom} = button.getBoundingClientRect();
    windowMenu.style.left = Math.max(4, Math.min(left, innerWidth - windowMenu.offsetWidth - 4)) + "px";
    windowMenu.style.top = bottom + 7 + "px";
    button.setAttribute("aria-expanded", "true");
    actions.find(action => !action.disabled).focus();
  }

  windowMenu.onclick = ({target}) => {
    const action = target.closest("[data-window-action]")?.dataset.windowAction;
    if (!context || !action || target.disabled) return;
    const {box, bringForward} = context;
    closeContext(true);
    box[action]();
    if (action === "restore" || action === "maximize") bringForward();
  };
  windowMenu.onkeydown = event => {
    const available = actions.filter(action => !action.disabled);
    const at = available.indexOf(document.activeElement);
    const offsets = {ArrowDown: 1, ArrowUp: -1};
    if (["Escape", "Tab"].includes(event.key)) {
      if (event.key === "Escape") event.preventDefault();
      closeContext(true);
    } else if (Object.hasOwn(offsets, event.key) || ["Home", "End"].includes(event.key)) {
      event.preventDefault();
      const index = event.key === "Home" ? 0 : event.key === "End" ? available.length - 1
        : (at + offsets[event.key] + available.length) % available.length;
      available[index].focus();
    }
  };

  function open(options, {focus, onclose} = {}) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "task";
    button.textContent = options.title;
    button.title = options.title;
    button.setAttribute("aria-haspopup", "menu");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-controls", windowMenu.id);
    const setActive = active => button.setAttribute("aria-pressed", String(active));
    const box = new WinBox({...options, onfocus() { setActive(true); }, onblur() { setActive(false); },
      onminimize() { setActive(false); }, onclose() {
        onclose?.();
        if (context?.button === button) closeContext(true);
        const focused = document.activeElement === button || document.activeElement === document.body;
        button.remove();
        if (focused) toggle.focus();
      }});
    const bringForward = () => {
      if (box.min) box.restore();
      box.focus();
      focus?.();
    };
    const show = () => openContext(button, box, bringForward);
    let press, start, longPress = false;
    const cancelPress = () => { clearTimeout(press); start = null; };
    button.onpointerdown = event => {
      longPress = false;
      if (event.pointerType !== "touch" || !event.isPrimary) return;
      start = [event.clientX, event.clientY];
      press = setTimeout(() => {
        longPress = true;
        cancelPress();
        show();
      }, 550);
    };
    button.onpointermove = event => {
      if (start && Math.hypot(event.clientX - start[0], event.clientY - start[1]) > 10) cancelPress();
    };
    button.onpointercancel = button.onpointerup = cancelPress;
    button.oncontextmenu = event => {
      event.preventDefault();
      if (event.pointerType === "touch") longPress = true;
      cancelPress();
      show();
    };
    button.onkeydown = event => {
      if (event.key !== "ContextMenu" && !(event.shiftKey && event.key === "F10")) return;
      event.preventDefault();
      show();
    };
    button.onclick = event => {
      if (longPress && event.detail > 0) return;
      closeContext();
      showMenu(false);
      bringForward();
    };
    tasks.append(button);
    return box;
  }

  return {bar, bindLauncher, open};
}
