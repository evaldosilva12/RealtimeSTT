const { app, BrowserWindow, desktopCapturer, globalShortcut, ipcMain, screen, session } = require("electron");
const { spawn } = require("child_process");
const path = require("path");
const fs = require("fs");

const APP_DIR = path.resolve(__dirname, "..");
const REPO_ROOT = path.resolve(APP_DIR, "..");
const WS_PORT = "8015";

let controlWindow = null;
let overlayWindow = null;
let passControlWindow = null;
let backendProcess = null;
let passThrough = false;
let overlayLocked = false;
let overlayOpacity = 1;
let failedShortcuts = [];
// The overlay grows downward while a long speech is on screen (see syncWindowHeight in overlay.js).
// Base height is the height the user chose; the extra is added below it and taken away again.
const OVERLAY_MIN_WIDTH = 420;
const OVERLAY_MIN_HEIGHT = 240;
let overlayBaseHeight = 0;
let overlayExtraHeight = 0;

// Global shortcuts that drive the overlay without touching the mouse (they also work in pass-through mode).
const OVERLAY_COMMAND_SHORTCUTS = [
  ["CommandOrControl+Shift+1", "answer"],
  ["CommandOrControl+Shift+2", "quick"],
  ["CommandOrControl+Shift+3", "clear"],
  ["CommandOrControl+Shift+4", "ask"],
  ["CommandOrControl+Shift+5", "toggle-lines"],
  ["CommandOrControl+Shift+6", "font-down"],
  ["CommandOrControl+Shift+7", "font-up"],
  ["CommandOrControl+Shift+8", "toggle-auto"],
  ["CommandOrControl+Shift+9", "history"],
  ["CommandOrControl+Shift+Up", "scroll-up"],
  ["CommandOrControl+Shift+Down", "scroll-down"],
  // Prepared answers offered in the overlay, left to right.
  ["Alt+Shift+1", "bank-1"],
  ["Alt+Shift+2", "bank-2"],
  ["Alt+Shift+3", "bank-3"],
  ["Alt+Shift+4", "bank-4"],
];

function resolvePython() {
  const candidates = [
    path.join(APP_DIR, "venv", "Scripts", "python.exe"),
    path.join(REPO_ROOT, "venv", "Scripts", "python.exe"),
  ];
  return candidates.find((candidate) => fs.existsSync(candidate)) || "python";
}

function broadcast(channel, payload) {
  for (const window of [controlWindow, overlayWindow]) {
    if (window && !window.isDestroyed()) {
      window.webContents.send(channel, payload);
    }
  }
}

function startBackend() {
  // INTERVIEW_COPILOT_NO_BACKEND=1: the server is started by hand, for example tests/simulate_interview.py.
  if (backendProcess || process.env.INTERVIEW_COPILOT_NO_BACKEND) {
    return;
  }

  const python = resolvePython();
  backendProcess = spawn(python, ["server.py"], {
    cwd: APP_DIR,
    env: {
      ...process.env,
      INTERVIEW_COPILOT_WS_PORT: WS_PORT,
      MEETING_COPILOT_HOST: "localhost",
    },
    windowsHide: false,
    stdio: ["ignore", "pipe", "pipe"],
  });

  broadcast("backend:status", { status: "starting", pid: backendProcess.pid });

  backendProcess.stdout.on("data", (data) => {
    broadcast("backend:status", { status: "running", stream: "stdout", message: data.toString() });
  });

  backendProcess.stderr.on("data", (data) => {
    broadcast("backend:status", { status: "running", stream: "stderr", message: data.toString() });
  });

  backendProcess.on("exit", (code) => {
    broadcast("backend:status", { status: "stopped", code });
    backendProcess = null;
  });

  backendProcess.on("error", (error) => {
    broadcast("backend:status", { status: "error", message: error.message });
    backendProcess = null;
  });
}

function stopBackend() {
  if (!backendProcess) {
    return;
  }
  backendProcess.kill();
  backendProcess = null;
}

function createControlWindow() {
  controlWindow = new BrowserWindow({
    width: 1280,
    height: 820,
    minWidth: 980,
    minHeight: 640,
    title: "Interview Copilot Control",
    backgroundColor: "#0d1014",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });

  controlWindow.loadFile(path.join(APP_DIR, "index.html"));
  controlWindow.on("closed", () => {
    controlWindow = null;
  });
}

// Where the overlay was and how large, kept between runs.
function overlayBoundsFile() {
  return path.join(app.getPath("userData"), "overlay-window.json");
}

function savedOverlayBounds() {
  let saved;
  try {
    saved = JSON.parse(fs.readFileSync(overlayBoundsFile(), "utf8"));
  } catch {
    return null;
  }
  if (!["x", "y", "width", "height"].every((key) => Number.isFinite(saved?.[key]))) {
    return null;
  }
  // The screen may have changed since (another monitor, another resolution): keep it fully visible.
  const area = screen.getDisplayMatching(saved).workArea;
  const width = Math.round(Math.min(Math.max(saved.width, OVERLAY_MIN_WIDTH), area.width));
  const height = Math.round(Math.min(Math.max(saved.height, OVERLAY_MIN_HEIGHT), area.height));
  return {
    width,
    height,
    x: Math.round(Math.min(Math.max(saved.x, area.x), area.x + area.width - width)),
    y: Math.round(Math.min(Math.max(saved.y, area.y), area.y + area.height - height)),
  };
}

let overlayBoundsTimer = null;

// The height that is saved is the one the user chose, without what a long speech added.
function saveOverlayBoundsSoon() {
  clearTimeout(overlayBoundsTimer);
  overlayBoundsTimer = setTimeout(() => {
    if (!overlayWindow || overlayWindow.isDestroyed()) {
      return;
    }
    const { x, y, width } = overlayWindow.getBounds();
    try {
      fs.writeFileSync(overlayBoundsFile(), JSON.stringify({ x, y, width, height: overlayBaseHeight }));
    } catch (error) {
      console.warn(`Overlay position not saved: ${error.message}`);
    }
  }, 500);
}

function createOverlayWindow() {
  // Tall by default: it sits on top of the meeting, and the answer needs the room.
  const workArea = screen.getPrimaryDisplay().workArea;
  const bounds = savedOverlayBounds() || {
    width: 780,
    height: Math.max(OVERLAY_MIN_HEIGHT, Math.min(720, workArea.height - 220)),
    x: workArea.x + 80,
    y: workArea.y + 40,
  };
  overlayBaseHeight = bounds.height;
  overlayExtraHeight = 0;
  overlayWindow = new BrowserWindow({
    ...bounds,
    minWidth: OVERLAY_MIN_WIDTH,
    minHeight: OVERLAY_MIN_HEIGHT,
    title: "Interview Copilot Overlay",
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    skipTaskbar: false,
    resizable: true,
    backgroundColor: "#00000000",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });

  overlayWindow.setAlwaysOnTop(true, "screen-saver");
  overlayWindow.loadFile(path.join(APP_DIR, "overlay.html"));
  // Only a resize by the user: it sets the height the window goes back to.
  overlayWindow.on("will-resize", (_event, newBounds) => {
    overlayBaseHeight = Math.max(OVERLAY_MIN_HEIGHT, newBounds.height - overlayExtraHeight);
  });
  overlayWindow.on("move", positionPassControlWindow);
  overlayWindow.on("resize", positionPassControlWindow);
  overlayWindow.on("move", saveOverlayBoundsSoon);
  overlayWindow.on("resize", saveOverlayBoundsSoon);
  overlayWindow.on("show", updatePassControlVisibility);
  overlayWindow.on("hide", updatePassControlVisibility);
  overlayWindow.on("closed", () => {
    overlayWindow = null;
    updatePassControlVisibility();
  });
}

function setOverlayExtraHeight(value) {
  if (!overlayWindow || overlayWindow.isDestroyed()) {
    return { granted: 0, baseHeight: overlayBaseHeight };
  }
  const bounds = overlayWindow.getBounds();
  const workArea = screen.getDisplayMatching(bounds).workArea;
  // Never past the bottom of the screen: the rest of the speech scrolls inside the overlay.
  const room = Math.max(0, workArea.y + workArea.height - bounds.y - overlayBaseHeight);
  const wanted = Math.max(0, Math.round(Number(value) || 0));
  const granted = Math.min(wanted, room);
  if (granted !== overlayExtraHeight) {
    overlayExtraHeight = granted;
    // Only the height: the position is not sent back, so it cannot drift on a scaled display.
    overlayWindow.setBounds({ height: overlayBaseHeight + granted });
  }
  return { granted, baseHeight: overlayBaseHeight };
}

function createPassControlWindow() {
  passControlWindow = new BrowserWindow({
    width: 312,
    height: 46,
    show: false,
    frame: false,
    transparent: true,
    alwaysOnTop: true,
    skipTaskbar: true,
    resizable: false,
    movable: true,
    backgroundColor: "#00000000",
    webPreferences: {
      preload: path.join(__dirname, "preload.cjs"),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  });

  passControlWindow.setAlwaysOnTop(true, "screen-saver");
  passControlWindow.loadFile(path.join(APP_DIR, "pass_controls.html"));
  passControlWindow.on("closed", () => {
    passControlWindow = null;
  });
}

function positionPassControlWindow() {
  if (!overlayWindow || !passControlWindow || overlayWindow.isDestroyed() || passControlWindow.isDestroyed()) {
    return;
  }

  const overlayBounds = overlayWindow.getBounds();
  const controlBounds = passControlWindow.getBounds();
  passControlWindow.setBounds({
    x: overlayBounds.x + overlayBounds.width - controlBounds.width - 12,
    y: overlayBounds.y + 10,
    width: controlBounds.width,
    height: controlBounds.height,
  });
}

function updatePassControlVisibility() {
  if (!passControlWindow || passControlWindow.isDestroyed()) {
    return;
  }

  const shouldShow = Boolean(overlayWindow && !overlayWindow.isDestroyed() && overlayWindow.isVisible() && (passThrough || overlayLocked));
  if (shouldShow) {
    positionPassControlWindow();
    passControlWindow.showInactive();
    passControlWindow.setAlwaysOnTop(true, "screen-saver");
  } else {
    passControlWindow.hide();
  }
}

function emitOverlayState() {
  broadcast("overlay:state", {
    passThrough,
    locked: overlayLocked,
    opacity: overlayOpacity,
    visible: Boolean(overlayWindow?.isVisible()),
    failedShortcuts,
  });
  updatePassControlVisibility();
}

function setPassThrough(value) {
  passThrough = value;
  if (overlayWindow && !overlayWindow.isDestroyed()) {
    overlayWindow.setIgnoreMouseEvents(passThrough, { forward: true });
  }
  emitOverlayState();
  return { passThrough, locked: overlayLocked, opacity: overlayOpacity };
}

function setOverlayLocked(value) {
  overlayLocked = value;
  if (overlayWindow && !overlayWindow.isDestroyed()) {
    overlayWindow.setMovable(!overlayLocked);
    overlayWindow.setResizable(!overlayLocked);
  }
  emitOverlayState();
  return { passThrough, locked: overlayLocked, opacity: overlayOpacity };
}

function setOverlayOpacity(value) {
  const parsed = Number(value);
  // Only the background fades (CSS), so the text stays fully readable.
  overlayOpacity = Math.min(1, Math.max(0.35, Number.isFinite(parsed) ? parsed : 1));
  emitOverlayState();
  return { passThrough, locked: overlayLocked, opacity: overlayOpacity };
}

function toggleOverlay() {
  if (!overlayWindow || overlayWindow.isDestroyed()) {
    createOverlayWindow();
    return;
  }
  if (overlayWindow.isVisible()) {
    overlayWindow.hide();
  } else {
    overlayWindow.showInactive();
    overlayWindow.setAlwaysOnTop(true, "screen-saver");
  }
  emitOverlayState();
}

function registerShortcuts() {
  globalShortcut.register("CommandOrControl+Shift+O", toggleOverlay);
  globalShortcut.register("CommandOrControl+Shift+P", () => setPassThrough(!passThrough));
  globalShortcut.register("CommandOrControl+Shift+C", () => {
    if (!controlWindow || controlWindow.isDestroyed()) {
      createControlWindow();
    }
    controlWindow.show();
    controlWindow.focus();
  });
  globalShortcut.register("CommandOrControl+Shift+L", () => setOverlayLocked(!overlayLocked));

  failedShortcuts = [];
  for (const [accelerator, command] of OVERLAY_COMMAND_SHORTCUTS) {
    const ok = globalShortcut.register(accelerator, () => sendOverlayCommand(command));
    if (!ok) {
      failedShortcuts.push(accelerator);
      console.warn(`Shortcut ${accelerator} (${command}) could not be registered; another app may own it.`);
    }
  }
}

function sendOverlayCommand(command) {
  if (overlayWindow && !overlayWindow.isDestroyed()) {
    overlayWindow.webContents.send("overlay:command", command);
  }
}

app.whenReady().then(() => {
  session.defaultSession.setPermissionRequestHandler((_webContents, permission, callback) => {
    callback(["media", "display-capture"].includes(permission));
  });

  if (session.defaultSession.setDisplayMediaRequestHandler) {
    session.defaultSession.setDisplayMediaRequestHandler(async (_request, callback) => {
      const sources = await desktopCapturer.getSources({ types: ["screen"] });
      callback({ video: sources[0], audio: "loopback" });
    });
  }

  startBackend();
  createControlWindow();
  createOverlayWindow();
  createPassControlWindow();
  registerShortcuts();
});

ipcMain.handle("control:show", () => {
  if (!controlWindow || controlWindow.isDestroyed()) {
    createControlWindow();
  }
  controlWindow.show();
  controlWindow.focus();
});

ipcMain.handle("overlay:toggle", () => toggleOverlay());
ipcMain.handle("overlay:toggle-pass-through", () => setPassThrough(!passThrough));
ipcMain.handle("overlay:toggle-lock", () => setOverlayLocked(!overlayLocked));
ipcMain.handle("overlay:set-opacity", (_event, opacity) => setOverlayOpacity(opacity));
ipcMain.handle("overlay:set-extra-height", (_event, height) => setOverlayExtraHeight(height));
ipcMain.handle("overlay:get-state", () => ({
  passThrough,
  locked: overlayLocked,
  opacity: overlayOpacity,
  visible: Boolean(overlayWindow?.isVisible()),
  failedShortcuts,
}));

app.on("window-all-closed", () => {
  if (process.platform !== "darwin") {
    app.quit();
  }
});

app.on("will-quit", () => {
  globalShortcut.unregisterAll();
  stopBackend();
});
