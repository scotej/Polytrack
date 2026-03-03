#!/usr/bin/env python3
"""PolyTrack Python Control Center.

- Pure-Python desktop GUI (Tkinter) for launching and managing PolyTrack runs.
- Opens each run in an individual browser window.
- Runs a Python GA trainer loop with live stats/graphs.
- Saves and loads complete progress snapshots under progress/<track>/.

Run with:
    python3 main.py
"""

from __future__ import annotations

import datetime
import functools
import hashlib
import http.server
import json
import math
import os
import platform
import queue
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import ssl
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import FIRST_COMPLETED
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import wait
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from tkinter import messagebox
from tkinter import ttk
from typing import Callable

try:
    from selenium import webdriver
    from selenium.webdriver.common.action_chains import ActionChains
    from selenium.webdriver.common.by import By
    from selenium.webdriver.common.keys import Keys
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    SELENIUM_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    webdriver = None
    ActionChains = None
    By = None
    Keys = None
    EC = None
    WebDriverWait = None
    SELENIUM_AVAILABLE = False


# =============================
# Browser + server plumbing
# =============================


@dataclass(frozen=True)
class BrowserSpec:
    name: str
    executable: str
    chromium_family: bool


def browser_candidates(name: str) -> list[str]:
    system = platform.system().lower()

    if system == "darwin":
        mac_paths = {
            "chrome": [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "google-chrome",
                "chrome",
            ],
            "chromium": [
                "/Applications/Chromium.app/Contents/MacOS/Chromium",
                "chromium",
                "chromium-browser",
            ],
            "edge": [
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
                "microsoft-edge",
                "msedge",
            ],
            "firefox": [
                "/Applications/Firefox.app/Contents/MacOS/firefox",
                "firefox",
            ],
        }
        return mac_paths.get(name, [])

    if system == "linux":
        linux_bins = {
            "chrome": ["google-chrome", "google-chrome-stable", "chrome"],
            "chromium": ["chromium", "chromium-browser"],
            "edge": ["microsoft-edge", "microsoft-edge-stable", "msedge"],
            "firefox": ["firefox"],
        }
        return linux_bins.get(name, [])

    if system == "windows":
        windows_bins = {
            "chrome": ["chrome.exe"],
            "chromium": ["chromium.exe"],
            "edge": ["msedge.exe"],
            "firefox": ["firefox.exe"],
        }
        return windows_bins.get(name, [])

    return []


def resolve_browser_executable(name: str) -> str | None:
    for candidate in browser_candidates(name):
        if os.path.isabs(candidate):
            if os.path.exists(candidate):
                return candidate
            continue
        found = shutil.which(candidate)
        if found:
            return found
    return None


def resolve_browser_spec(choice: str) -> BrowserSpec | None:
    if choice == "default":
        return None

    names = [choice]
    if choice == "auto":
        # For this WASM-heavy app, prefer Chromium-family first.
        names = ["chrome", "chromium", "edge", "firefox"]

    for name in names:
        executable = resolve_browser_executable(name)
        if executable:
            return BrowserSpec(
                name=name,
                executable=executable,
                chromium_family=name in {"chrome", "chromium", "edge"},
            )
    return None


def chromium_flags(profile_dir: str, window_index: int) -> list[str]:
    col = window_index % 4
    row = window_index // 4
    x_pos = 28 + col * 420
    y_pos = 80 + row * 320

    return [
        f"--user-data-dir={profile_dir}",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        "--disable-sync",
        "--mute-audio",
        "--autoplay-policy=no-user-gesture-required",
        "--disable-features=TranslateUI,MediaRouter",
        "--window-size=1280,860",
        f"--window-position={x_pos},{y_pos}",
    ]


class QuietHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    PROXY_ROUTE = "/__ga_proxy"
    PROXY_ALLOWED_HOSTS = {"vps.kodub.com"}

    def log_message(self, format: str, *args) -> None:
        pass

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()

    def _handle_proxy(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != self.PROXY_ROUTE:
            self.send_error(404)
            return

        qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)
        target = str((qs.get("url") or [""])[0]).strip()
        if not target:
            self.send_error(400, "Missing 'url' query parameter")
            return

        target_parsed = urllib.parse.urlparse(target)
        if target_parsed.scheme != "https" or target_parsed.netloc not in self.PROXY_ALLOWED_HOSTS:
            self.send_error(403, "Proxy target is not allowed")
            return

        try:
            req = urllib.request.Request(
                target,
                headers={
                    "User-Agent": "PolyTrackGAControlCenter/1.0",
                    "Accept": "*/*",
                },
            )
            with urllib.request.urlopen(req, timeout=15, context=ssl._create_unverified_context()) as resp:
                body = resp.read()
                status = int(getattr(resp, "status", 200) or 200)
                content_type = str(resp.headers.get("Content-Type", "application/octet-stream"))
        except Exception as err:
            self.send_error(502, f"Upstream fetch failed: {err}")
            return

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == self.PROXY_ROUTE:
            self._handle_proxy()
            return
        try:
            super().do_GET()
        except (BrokenPipeError, ConnectionResetError):
            # Browser closed while static asset streamed; safe to ignore.
            return


class StaticServer:
    def __init__(self, root_dir: str) -> None:
        self.root_dir = root_dir
        self.httpd: http.server.ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.base_url: str | None = None

    @property
    def running(self) -> bool:
        return self.httpd is not None

    def start(self) -> str:
        if self.httpd is not None:
            return self.base_url or ""

        handler_cls = functools.partial(QuietHTTPRequestHandler, directory=self.root_dir)
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        self.base_url = f"http://localhost:{self.httpd.server_address[1]}"

        def run_server() -> None:
            assert self.httpd is not None
            self.httpd.serve_forever()

        self.thread = threading.Thread(target=run_server, daemon=True)
        self.thread.start()
        return self.base_url

    def stop(self) -> None:
        if self.httpd is not None:
            try:
                self.httpd.shutdown()
            except Exception:
                pass
            try:
                self.httpd.server_close()
            except Exception:
                pass

        if self.thread is not None:
            self.thread.join(timeout=1.5)

        self.httpd = None
        self.thread = None
        self.base_url = None


@dataclass
class RunWindow:
    run_id: str
    process: subprocess.Popen[bytes] | None
    profile_dir: str | None
    launched_at: float
    url: str
    window_handle: str | None = None
    headless: bool = False
    status: str = "queued"
    progress_pct: float = 0.0
    detail: str = "Pending launch"
    updated_at: float = field(default_factory=time.time)


class BrowserRunManager:
    def __init__(self, logger) -> None:
        self.logger = logger
        self.runs: dict[str, RunWindow] = {}
        self.selenium_drivers: dict[str, object] = {}
        self.live_eval_counts: dict[str, int] = {}
        self.live_eval_counts_lock = threading.Lock()
        # Keep automation in the background unless an explicit UI action asks to focus.
        self.allow_window_activation = False

    def _set_run_state(
        self,
        run_id: str,
        *,
        progress_pct: float | None = None,
        status: str | None = None,
        detail: str | None = None,
    ) -> None:
        run = self.runs.get(run_id)
        if run is None:
            return
        if progress_pct is not None:
            run.progress_pct = max(0.0, min(100.0, float(progress_pct)))
        if status is not None:
            run.status = str(status)
        if detail is not None:
            run.detail = str(detail)
        run.updated_at = time.time()

    def _run_alive(self, run: RunWindow) -> bool:
        if run.run_id in self.selenium_drivers:
            # Avoid cross-thread WebDriver calls from the UI loop while trainer scripts run.
            # We treat registered Selenium sessions as alive unless explicitly removed.
            return self.selenium_drivers.get(run.run_id) is not None
        if run.process is None:
            # Default browser launches are external; treat them as alive while tracked.
            return True
        return run.process.poll() is None

    def _supports_selenium_launch(self, spec: BrowserSpec | None) -> bool:
        if not SELENIUM_AVAILABLE:
            return False
        if spec is None:
            return False
        return spec.name in {"chrome", "chromium", "edge"}

    @staticmethod
    def _is_worker_run(run_id: str) -> bool:
        return str(run_id).strip().lower() != "run1"

    @staticmethod
    def _track_button_label(track: str) -> str | None:
        match = re.fullmatch(r"(summer|winter|desert)([0-9]+)", track.strip().lower())
        if not match:
            return None
        season = match.group(1).capitalize()
        num = match.group(2)
        return f"{season} {num}"

    @staticmethod
    def _with_ga_auto_start(url: str, enabled: bool) -> str:
        try:
            parsed = urllib.parse.urlsplit(url)
            query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
            updated: list[tuple[str, str]] = []
            replaced = False
            for key, value in query:
                if key == "gaAutoStart":
                    updated.append((key, "1" if enabled else "0"))
                    replaced = True
                else:
                    updated.append((key, value))
            if not replaced:
                updated.append(("gaAutoStart", "1" if enabled else "0"))
            next_query = urllib.parse.urlencode(updated)
            return urllib.parse.urlunsplit(
                (parsed.scheme, parsed.netloc, parsed.path, next_query, parsed.fragment)
            )
        except Exception:
            return url

    def _bridge_snapshot(self, *, driver) -> dict[str, object] | None:
        if driver is None:
            return None
        try:
            result = driver.execute_script(
                """
                return (function(){
                  function readRunId() {
                    try {
                      if (window.__polytrackGaRunId) {
                        var marker = String(window.__polytrackGaRunId).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 40);
                        if (marker) {
                          return marker;
                        }
                      }
                      var params = new URLSearchParams(window.location.search || "");
                      var raw = params.get("gaRunId");
                      if (raw) {
                        var normalized = String(raw).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 40);
                        if (normalized) {
                          return normalized;
                        }
                      }
                    } catch (err) {}
                    return "run1";
                  }

                  function parseJson(raw) {
                    if (!raw) {
                      return null;
                    }
                    try {
                      return JSON.parse(raw);
                    } catch (err) {
                      return null;
                    }
                  }

                  var runId = readRunId();
                  var telemetryChannelName = "polytrack_ga_telemetry_v1_" + runId;
                  var controlChannelName = "polytrack_ga_control_v1_" + runId;
                  var storageKey = "polytrack_ga_telemetry_latest_v1_" + runId;
                  var errorKey = "polytrack_ga_telemetry_error_v1_" + runId;
                  var listenerKey = "polytrack_ga_telemetry_listener_v1_" + runId;
                  var ping = {
                    type: "listener-ping",
                    sentAt: Date.now(),
                    source: "python-ga-autostart-check",
                  };
                  var ensureControl = {
                    type: "ensure-control",
                    sentAt: Date.now(),
                    source: "python-ga-autostart-check",
                  };

                  try {
                    localStorage.setItem(listenerKey, String(Date.now()));
                  } catch (err) {}

                  var channels = [];
                  try {
                    var telemetryChannel = new BroadcastChannel(telemetryChannelName);
                    channels.push(telemetryChannel);
                    telemetryChannel.postMessage(ping);
                    telemetryChannel.postMessage(ensureControl);
                  } catch (err) {}
                  try {
                    var controlChannel = new BroadcastChannel(controlChannelName);
                    channels.push(controlChannel);
                    controlChannel.postMessage(ping);
                    controlChannel.postMessage(ensureControl);
                  } catch (err) {}
                  for (var i = 0; i < channels.length; i += 1) {
                    try {
                      channels[i].close();
                    } catch (err) {}
                  }

                  var payload = null;
                  var payloadSeq = null;
                  try {
                    var raw = localStorage.getItem(storageKey);
                    var parsed = parseJson(raw);
                    if (parsed && typeof parsed === "object") {
                      payload = parsed.message && typeof parsed.message === "object" ? parsed.message : null;
                      payloadSeq = Number(parsed.seq || 0) || 0;
                    }
                  } catch (err) {}

                  var errPayload = null;
                  try {
                    errPayload = parseJson(localStorage.getItem(errorKey));
                  } catch (err) {
                    errPayload = null;
                  }

                  var carCount = null;
                  if (payload && Array.isArray(payload.cars)) {
                    carCount = payload.cars.length;
                  }

                  var uiButtons = [];
                  try {
                    var btns = Array.prototype.slice.call(document.querySelectorAll("button")).slice(0, 16);
                    for (var bi = 0; bi < btns.length; bi += 1) {
                      var text = String(btns[bi] && btns[bi].textContent ? btns[bi].textContent : "")
                        .replace(/\\s+/g, " ")
                        .trim()
                        .toLowerCase();
                      if (text && uiButtons.indexOf(text) < 0) {
                        uiButtons.push(text);
                      }
                    }
                  } catch (err) {}

                  var hasWatchExit = uiButtons.indexOf("watch") >= 0 && uiButtons.indexOf("exit") >= 0;
                  var hasOfficialTracks = false;
                  for (var uii = 0; uii < uiButtons.length; uii += 1) {
                    if (uiButtons[uii].indexOf("official tracks") >= 0) {
                      hasOfficialTracks = true;
                      break;
                    }
                  }
                  var hasPlay = uiButtons.indexOf("play") >= 0;
                  var controlReady = !!(payload && payload.controlReady);
                  var controlCarId = payload && typeof payload.controlCarId === "number" ? Number(payload.controlCarId) : null;
                  var selectedCarId = payload && typeof payload.selectedCarId === "number" ? Number(payload.selectedCarId) : null;

                  return {
                    runId: runId,
                    bridgeLoaded: !!window.__polytrackGaTelemetryBridgeLoaded,
                    seq: payloadSeq,
                    messageType: payload && payload.type ? String(payload.type) : null,
                    messageActive: !!(payload && payload.active),
                    messageReason: payload && payload.reason ? String(payload.reason) : null,
                    cars: carCount,
                    sentAt: payload && payload.sentAt ? Number(payload.sentAt) : null,
                    controlReady: controlReady,
                    controlCarId: controlCarId,
                    selectedCarId: selectedCarId,
                    uiButtons: uiButtons.slice(0, 10),
                    uiHasWatchExit: hasWatchExit,
                    uiHasOfficialTracks: hasOfficialTracks,
                    uiHasPlay: hasPlay,
                    errorStage: errPayload && errPayload.stage ? String(errPayload.stage) : null,
                    errorMessage: errPayload && errPayload.message ? String(errPayload.message) : null,
                    url: String((window && window.location && window.location.href) || ""),
                    visibility: (document && document.visibilityState) ? String(document.visibilityState) : "unknown",
                  };
                })();
                """
            )
        except Exception:
            return None
        return result if isinstance(result, dict) else None

    def _wait_for_bridge_active_map(self, *, driver, timeout_s: float) -> tuple[bool, dict[str, object] | None]:
        if driver is None:
            return False, None
        end = time.time() + max(0.4, float(timeout_s))
        last: dict[str, object] | None = None
        while time.time() < end:
            snapshot = self._bridge_snapshot(driver=driver)
            if isinstance(snapshot, dict):
                last = snapshot
                msg_type = str(snapshot.get("messageType") or "")
                active = bool(snapshot.get("messageActive", False))
                cars_raw = snapshot.get("cars")
                cars = int(cars_raw) if isinstance(cars_raw, (int, float)) else 0
                reason = str(snapshot.get("messageReason") or "")
                control_ready = bool(snapshot.get("controlReady", False))
                ui_watch_exit = bool(snapshot.get("uiHasWatchExit", False))
                ui_official_tracks = bool(snapshot.get("uiHasOfficialTracks", False))
                ui_has_play = bool(snapshot.get("uiHasPlay", False))
                if (
                    msg_type == "telemetry"
                    and active
                    and cars > 0
                    and control_ready
                    and not ui_watch_exit
                    and not ui_official_tracks
                ):
                    return True, snapshot
                if (
                    msg_type == "status"
                    and active
                    and reason in {"map-opened", "map-active"}
                    and control_ready
                    and not ui_watch_exit
                    and not ui_official_tracks
                    and not ui_has_play
                ):
                    return True, snapshot
            time.sleep(0.22)
        return False, last

    def _auto_start_track_in_window(
        self,
        *,
        driver,
        track: str,
        timeout_s: float = 16.0,
        run_id: str | None = None,
    ) -> bool:
        if driver is None:
            return False

        run_tag = run_id or "window"
        track_label = self._track_button_label(track)
        if not track_label:
            self.logger(f"{run_tag}: auto-start skipped: unsupported track format '{track}'")
            return False

        def click_xpath(xpath: str, timeout: float) -> bool:
            if WebDriverWait is None or EC is None or By is None:
                return False
            try:
                WebDriverWait(driver, timeout).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                ).click()
                return True
            except Exception:
                return False

        def send_escape() -> bool:
            sent = False
            if By is not None and Keys is not None:
                try:
                    body = driver.find_element(By.TAG_NAME, "body")
                    body.send_keys(Keys.ESCAPE)
                    sent = True
                except Exception:
                    pass
            try:
                driver.execute_script(
                    """
                    (function(){
                      var evInit = {
                        key: "Escape",
                        code: "Escape",
                        keyCode: 27,
                        which: 27,
                        bubbles: true,
                        cancelable: true,
                      };
                      window.dispatchEvent(new KeyboardEvent("keydown", evInit));
                      window.dispatchEvent(new KeyboardEvent("keyup", evInit));
                    })();
                    """
                )
                sent = True
            except Exception:
                pass
            if not sent and ActionChains is not None and Keys is not None:
                try:
                    ActionChains(driver).send_keys(Keys.ESCAPE).perform()
                    sent = True
                except Exception:
                    pass
            return sent

        def step_click(*, allow_play: bool = True) -> tuple[list[str], dict[str, object] | None]:
            try:
                result = driver.execute_script(
                    """
                    return (function(trackLabel, allowPlay){
                      function norm(value) {
                        return String(value || "")
                          .toLowerCase()
                          .replace(/\\s+/g, " ")
                          .trim();
                      }
                      function uiPayload(
                        actions,
                        uiTexts,
                        leaderboardButtons,
                        selectedOpponents,
                        opponentSelectionChanged,
                        hasWatchButton,
                        hasPlayButton,
                        likelyTrackBrowser
                      ) {
                        return {
                          actions: actions,
                          ui: {
                            buttonTexts: uiTexts.slice(0, 18),
                            count: uiTexts.length,
                            opponentsVisible: leaderboardButtons.length,
                            opponentsSelected: selectedOpponents,
                            opponentSelectionChanged: opponentSelectionChanged,
                            hasWatchButton: hasWatchButton,
                            hasPlayButton: hasPlayButton,
                            likelyTrackBrowser: !!likelyTrackBrowser,
                          },
                        };
                      }
                      function visible(el) {
                        if (!el || !el.isConnected) {
                          return false;
                        }
                        var style = window.getComputedStyle(el);
                        if (!style || style.display === "none" || style.visibility === "hidden") {
                          return false;
                        }
                        var rect = el.getBoundingClientRect();
                        return rect.width > 1 && rect.height > 1;
                      }
                      function allCandidates() {
                        var selectors = [
                          "button",
                          "[role='button']",
                          ".button",
                          "a[role='button']",
                          "div[role='button']",
                        ];
                        var seen = [];
                        var out = [];
                        for (var s = 0; s < selectors.length; s += 1) {
                          var nodes = Array.prototype.slice.call(document.querySelectorAll(selectors[s]));
                          for (var n = 0; n < nodes.length; n += 1) {
                            var node = nodes[n];
                            if (!node || seen.indexOf(node) >= 0) {
                              continue;
                            }
                            seen.push(node);
                            out.push(node);
                          }
                        }
                        return out;
                      }

                      function clickFirst(predicate, candidates) {
                        for (var i = 0; i < candidates.length; i += 1) {
                          var element = candidates[i];
                          if (!visible(element)) {
                            continue;
                          }
                          var text = norm(element.textContent || "");
                          if (!text) {
                            continue;
                          }
                          if (!predicate(text, element)) {
                            continue;
                          }
                          try {
                            element.click();
                            return text;
                          } catch (err) {}
                        }
                        return null;
                      }

                      var actions = [];
                      var target = norm(trackLabel);
                      var candidates = allCandidates();
                      var uiTexts = [];
                      for (var c = 0; c < candidates.length; c += 1) {
                        var t = norm(candidates[c] && candidates[c].textContent);
                        if (t && uiTexts.indexOf(t) < 0) {
                          uiTexts.push(t);
                        }
                      }
                      var likelyTrackBrowser = (
                        uiTexts.indexOf("official tracks") >= 0 ||
                        uiTexts.indexOf("community tracks") >= 0 ||
                        uiTexts.indexOf("custom tracks") >= 0
                      );
                      var leaderboardButtons = [];
                      for (var lb = 0; lb < candidates.length; lb += 1) {
                        var candidate = candidates[lb];
                        if (!visible(candidate)) {
                          continue;
                        }
                        var clsName = norm(candidate.className || "");
                        if (clsName.indexOf("button main") >= 0) {
                          leaderboardButtons.push(candidate);
                        }
                      }
                      var selectedOpponents = 0;
                      var opponentSelectionChanged = false;
                      if (!likelyTrackBrowser) {
                        for (var so = 0; so < leaderboardButtons.length; so += 1) {
                          if (norm(leaderboardButtons[so].className || "").indexOf("selected") >= 0) {
                            selectedOpponents += 1;
                          }
                        }
                      }
                      if (!likelyTrackBrowser && leaderboardButtons.length > 0 && selectedOpponents < 3) {
                        for (var pick = 0; pick < leaderboardButtons.length && selectedOpponents < 3; pick += 1) {
                          var entry = leaderboardButtons[pick];
                          if (norm(entry.className || "").indexOf("selected") >= 0) {
                            continue;
                          }
                          try {
                            entry.click();
                            selectedOpponents += 1;
                            opponentSelectionChanged = true;
                            actions.push("opponent-select:" + String(selectedOpponents));
                          } catch (err) {}
                        }
                      }
                      var hasWatchButton = false;
                      var hasPlayButton = false;
                      for (var wp = 0; wp < candidates.length; wp += 1) {
                        var watchCandidate = candidates[wp];
                        if (!visible(watchCandidate)) {
                          continue;
                        }
                        var watchText = norm(watchCandidate.textContent || "");
                        var watchClass = norm(watchCandidate.className || "");
                        if (watchClass.indexOf("button watch") >= 0) {
                          hasWatchButton = true;
                        }
                        if (watchText === "play" && watchClass.indexOf("button play") >= 0) {
                          hasPlayButton = true;
                        }
                      }
                      var canPressPlay = !(!likelyTrackBrowser && leaderboardButtons.length > 0 && selectedOpponents <= 0);
                      if (opponentSelectionChanged) {
                        // Let selection state settle for one cycle before pressing play.
                        canPressPlay = false;
                      }
                      if (hasWatchButton && hasPlayButton && leaderboardButtons.length === 0) {
                        // Track detail/replay UI is still initializing opponents; avoid triggering replay too early.
                        canPressPlay = false;
                      }
                      var modalAction = clickFirst(function(text) {
                        return (
                          text === "continue" ||
                          text === "ok" ||
                          text === "okay" ||
                          text === "got it" ||
                          text === "close" ||
                          text === "dismiss" ||
                          text === "resume"
                        );
                      }, candidates);
                      if (modalAction) {
                        actions.push("modal:" + modalAction);
                        return uiPayload(
                          actions,
                          uiTexts,
                          leaderboardButtons,
                          selectedOpponents,
                          opponentSelectionChanged,
                          hasWatchButton,
                          hasPlayButton,
                          likelyTrackBrowser
                        );
                      }

                      var official = !likelyTrackBrowser ? clickFirst(function(text) {
                        return text.indexOf("official tracks") >= 0;
                      }, candidates) : null;
                      if (official) {
                        actions.push("official:" + official);
                        return uiPayload(
                          actions,
                          uiTexts,
                          leaderboardButtons,
                          selectedOpponents,
                          opponentSelectionChanged,
                          hasWatchButton,
                          hasPlayButton,
                          likelyTrackBrowser
                        );
                      }

                      var trackPick = likelyTrackBrowser
                        ? clickFirst(function(text) {
                            return text === target || text.indexOf(target) === 0;
                          }, candidates)
                        : null;
                      if (trackPick) {
                        actions.push("track:" + trackPick);
                        return uiPayload(
                          actions,
                          uiTexts,
                          leaderboardButtons,
                          selectedOpponents,
                          opponentSelectionChanged,
                          hasWatchButton,
                          hasPlayButton,
                          likelyTrackBrowser
                        );
                      }

                      var classPlay = (allowPlay !== false) && canPressPlay
                        ? clickFirst(function(text, button) {
                            var cls = norm(button.className || "");
                            return text === "play" && cls.indexOf("play") >= 0;
                          }, candidates)
                        : null;
                      if (classPlay) {
                        actions.push("play-class:" + classPlay);
                        return uiPayload(
                          actions,
                          uiTexts,
                          leaderboardButtons,
                          selectedOpponents,
                          opponentSelectionChanged,
                          hasWatchButton,
                          hasPlayButton,
                          likelyTrackBrowser
                        );
                      }

                      var playMain = (allowPlay !== false) && canPressPlay
                        ? clickFirst(function(text) {
                            return text === "play";
                          }, candidates)
                        : null;
                      if (playMain) {
                        actions.push("play-main:" + playMain);
                        return uiPayload(
                          actions,
                          uiTexts,
                          leaderboardButtons,
                          selectedOpponents,
                          opponentSelectionChanged,
                          hasWatchButton,
                          hasPlayButton,
                          likelyTrackBrowser
                        );
                      }

                      return uiPayload(
                        actions,
                        uiTexts,
                        leaderboardButtons,
                        selectedOpponents,
                        opponentSelectionChanged,
                        hasWatchButton,
                        hasPlayButton,
                        likelyTrackBrowser
                      );
                    })(arguments[0], arguments[1]);
                    """,
                    track_label,
                    bool(allow_play),
                )
            except Exception:
                return [], None

            if isinstance(result, dict):
                raw_actions = result.get("actions")
                raw_ui = result.get("ui")
                actions: list[str] = []
                if isinstance(raw_actions, list):
                    actions = [str(item) for item in raw_actions[:10]]
                ui_info: dict[str, object] | None = raw_ui if isinstance(raw_ui, dict) else None
                return actions, ui_info
            if isinstance(result, list):
                return [str(item) for item in result[:10]], None
            return [], None

        overall_timeout = max(12.0, min(48.0, float(timeout_s) * 2.6))
        bridge_ready, _ = self._wait_for_bridge_active_map(driver=driver, timeout_s=1.2)
        if bridge_ready:
            return True

        deadline = time.time() + overall_timeout
        last_snapshot: dict[str, object] | None = None
        last_actions: list[str] = []
        last_ui: dict[str, object] | None = None
        cycle = 0
        watch_exit_cycles = 0
        play_cooldown_until = 0.0
        last_escape_at = 0.0
        while time.time() < deadline:
            cycle += 1
            ok, snapshot = self._wait_for_bridge_active_map(driver=driver, timeout_s=0.9)
            if snapshot is not None:
                last_snapshot = snapshot
            if ok:
                return True

            # In-page click path first so play gating is based on current DOM, not stale state.
            clicked = False
            actions, ui = step_click(allow_play=(time.time() >= play_cooldown_until))
            if actions:
                last_actions.extend(actions[-6:])
                clicked = True
                now_ts = time.time()
                if any(str(action).startswith("track:") for action in actions):
                    # Give track detail UI time to render opponent controls before play.
                    play_cooldown_until = max(play_cooldown_until, now_ts + 3.2)
                if any(str(action).startswith("opponent-select:") for action in actions):
                    play_cooldown_until = max(play_cooldown_until, now_ts + 0.7)
                if any(str(action).startswith("key:escape") for action in actions):
                    play_cooldown_until = max(play_cooldown_until, now_ts + 1.8)
            if isinstance(ui, dict):
                last_ui = ui

            ui_texts = []
            if isinstance(last_ui, dict):
                maybe = last_ui.get("buttonTexts")
                if isinstance(maybe, list):
                    ui_texts = [str(item).strip().lower() for item in maybe if str(item).strip()]

            has_watch_exit = ("watch" in ui_texts) and ("exit" in ui_texts)
            watch_exit_cycles = (watch_exit_cycles + 1) if has_watch_exit else 0

            # Keep Selenium recovery minimal; aggressive fallback clicks can cause menu loops.
            if has_watch_exit and watch_exit_cycles >= 12 and (time.time() - last_escape_at) >= 2.0:
                if send_escape():
                    clicked = True
                    last_escape_at = time.time()
                    last_actions.append("key:escape")

            if len(last_actions) > 10:
                last_actions = last_actions[-10:]

            if cycle % 8 == 0:
                ui_hint = "-"
                if ui_texts:
                    ui_hint = ",".join(ui_texts[:6])
                opp_hint = ""
                if isinstance(last_ui, dict):
                    ov = last_ui.get("opponentsVisible")
                    os = last_ui.get("opponentsSelected")
                    if isinstance(ov, (int, float)) and isinstance(os, (int, float)):
                        opp_hint = f" opponents={int(os)}/{int(ov)}"
                if last_actions:
                    self.logger(f"{run_tag}: auto-start progress actions={last_actions} ui={ui_hint}{opp_hint}")
                elif ui_texts:
                    self.logger(f"{run_tag}: auto-start waiting ui={ui_hint}{opp_hint}")

            time.sleep(0.38 if clicked else 0.62)

        ok, snapshot = self._wait_for_bridge_active_map(driver=driver, timeout_s=2.0)
        if snapshot is not None:
            last_snapshot = snapshot
        if ok:
            return True

        if isinstance(last_snapshot, dict):
            ui_diag: dict[str, object] | None = None
            try:
                raw_diag = driver.execute_script(
                    """
                    return (function(){
                      function norm(v){ return String(v||'').replace(/\\s+/g,' ').trim(); }
                      var buttons = Array.prototype.slice.call(document.querySelectorAll('button')).slice(0, 16);
                      var buttonTexts = buttons
                        .map(function(b){ return norm(b.textContent); })
                        .filter(function(t){ return t.length > 0; });
                      var roleButtons = Array.prototype.slice.call(document.querySelectorAll('[role=\"button\"]')).slice(0, 16);
                      var roleTexts = roleButtons
                        .map(function(b){ return norm(b.textContent); })
                        .filter(function(t){ return t.length > 0; });
                      return {
                        buttonCount: document.querySelectorAll('button').length,
                        roleButtonCount: document.querySelectorAll('[role=\"button\"]').length,
                        buttonTexts: buttonTexts.slice(0, 10),
                        roleTexts: roleTexts.slice(0, 10),
                        title: String(document.title || ''),
                      };
                    })();
                    """
                )
                if isinstance(raw_diag, dict):
                    ui_diag = raw_diag
            except Exception:
                ui_diag = None
            self.logger(
                f"{run_tag}: auto-start failed for {track}; "
                f"snapshotRunId={last_snapshot.get('runId')} "
                f"bridgeLoaded={bool(last_snapshot.get('bridgeLoaded'))} "
                f"msgType={last_snapshot.get('messageType')} "
                f"active={bool(last_snapshot.get('messageActive'))} "
                f"cars={last_snapshot.get('cars')} "
                f"controlReady={bool(last_snapshot.get('controlReady'))} "
                f"controlCarId={last_snapshot.get('controlCarId')} "
                f"selectedCarId={last_snapshot.get('selectedCarId')} "
                f"reason={last_snapshot.get('messageReason')} "
                f"error={last_snapshot.get('errorStage') or '-'} "
                f"actions={last_actions or '-'} "
                f"watchExitCycles={watch_exit_cycles} "
                f"ui={ui_diag or last_ui or '-'} "
                f"url={last_snapshot.get('url') or '-'}"
            )
        else:
            self.logger(f"{run_tag}: auto-start failed for {track}: unable to confirm active map telemetry")
        return False

    def _inject_browser_instructions(self, *, driver, track: str) -> bool:
        if driver is None:
            return False
        try:
            driver.execute_script(
                """
                (function(track){
                  var panelId = 'py_control_help_overlay';
                  var panel = document.getElementById(panelId);
                  if (!panel) {
                    panel = document.createElement('div');
                    panel.id = panelId;
                    panel.style.position = 'fixed';
                    panel.style.top = '12px';
                    panel.style.right = '12px';
                    panel.style.zIndex = '2147483647';
                    panel.style.width = '330px';
                    panel.style.maxWidth = '42vw';
                    panel.style.padding = '10px 12px';
                    panel.style.border = '1px solid #5e8ba0';
                    panel.style.borderRadius = '10px';
                    panel.style.background = 'rgba(6, 16, 22, 0.84)';
                    panel.style.color = '#e9f2f7';
                    panel.style.font = '12px/1.4 -apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif';
                    panel.style.boxShadow = '0 10px 26px rgba(0,0,0,0.35)';
                    panel.innerHTML = ''
                      + '<div style=\"font-weight:700;font-size:12px;margin-bottom:6px;letter-spacing:.03em;text-transform:uppercase;color:#a8d7e6\">'
                      + 'Python Control Quick Guide'
                      + '</div>'
                      + '<div id=\"py_help_text\"></div>';
                    document.body.appendChild(panel);
                  }
                  var body = panel.querySelector('#py_help_text');
                  if (body) {
                    body.innerHTML = ''
                      + '<div>Track: <b>' + String(track || 'summer1') + '</b></div>'
                      + '<div>1. This window auto-loads the selected map.</div>'
                      + '<div>2. Use desktop app -> <b>Trainer</b> tab to start/stop training.</div>'
                      + '<div>3. Use <b>Pause + Show Best</b> to pause trainer and replay the current best policy live.</div>'
                      + '<div>4. In-game: press <b>Esc</b> for menu, use <b>Exit</b> to leave run.</div>';
                  }
                })(arguments[0]);
                """,
                track,
            )
            return True
        except Exception:
            return False

    def pick_main_run_id(self) -> str | None:
        if not self.runs:
            return None
        # Prefer non-headless run1; otherwise pick first visible run, then fallback.
        visible = [run_id for run_id, run in self.runs.items() if not run.headless]
        if visible:
            keys = sorted(visible, key=lambda run_id: (0 if run_id == "run1" else 1, run_id))
            return keys[0]
        keys = sorted(self.runs.keys(), key=lambda run_id: (0 if run_id == "run1" else 1, run_id))
        return keys[0] if keys else None

    def pick_focus_run_id(self) -> str | None:
        if not self.runs:
            return None

        # Best target for Pause+ShowBest is a visible Selenium-backed run.
        visible_selenium = [
            run_id
            for run_id, run in self.runs.items()
            if (not run.headless and run_id in self.selenium_drivers)
        ]
        if visible_selenium:
            return sorted(visible_selenium, key=lambda run_id: (0 if run_id == "run1" else 1, run_id))[0]

        visible_any = [run_id for run_id, run in self.runs.items() if not run.headless]
        if visible_any:
            return sorted(visible_any, key=lambda run_id: (0 if run_id == "run1" else 1, run_id))[0]

        selenium_any = [run_id for run_id in self.runs.keys() if run_id in self.selenium_drivers]
        if selenium_any:
            return sorted(selenium_any, key=lambda run_id: (0 if run_id == "run1" else 1, run_id))[0]

        return self.pick_main_run_id()

    def focus_and_prepare_run(
        self,
        *,
        run_id: str,
        track: str,
        show_instructions: bool = True,
        focus_window: bool = True,
        timeout_s: float = 22.0,
    ) -> bool:
        run = self.runs.get(run_id)
        if run is None:
            return False

        driver = self.selenium_drivers.get(run_id)
        if driver is not None:
            try:
                if run.window_handle and (focus_window or self.allow_window_activation):
                    driver.switch_to.window(run.window_handle)
            except Exception:
                pass
            if focus_window:
                try:
                    driver.execute_script("window.focus();")
                except Exception:
                    pass

            started = self._auto_start_track_in_window(
                driver=driver,
                track=track,
                timeout_s=float(max(4.0, timeout_s)),
                run_id=run_id,
            )
            if show_instructions:
                self._inject_browser_instructions(driver=driver, track=track)
            if started:
                self._set_run_state(
                    run_id,
                    progress_pct=100.0,
                    status="focused",
                    detail=f"Run ready on {track}",
                )
                return True

            self._set_run_state(
                run_id,
                progress_pct=72.0,
                status="manual",
                detail=f"Could not confirm active {track} map",
            )
            self.logger(f"{run_id}: focus/prepare did not confirm active map telemetry")
            return False

        # Fallback for non-Selenium launches: open the URL again as best effort.
        try:
            webbrowser.open(run.url, new=1)
            self._set_run_state(run_id, status="focused", detail="Focused via default browser open")
            return True
        except Exception:
            return False

    def _driver_for_run(self, run_id: str):
        run = self.runs.get(run_id)
        if run is None:
            return None
        driver = self.selenium_drivers.get(run_id)
        if driver is None:
            return None
        if self.allow_window_activation:
            try:
                if run.window_handle:
                    driver.switch_to.window(run.window_handle)
            except Exception:
                pass
        return driver

    def _ensure_live_policy_helper(self, *, driver, track: str, penalties: dict[str, float]) -> bool:
        if driver is None:
            return False

        try:
            result = driver.execute_script(
                """
                return (function(trackName, penalties){
                  function safeNumber(value, fallback) {
                    var n = Number(value);
                    return Number.isFinite(n) ? n : fallback;
                  }
                  function clamp(value, minValue, maxValue) {
                    var n = Number(value);
                    if (!Number.isFinite(n)) {
                      return minValue;
                    }
                    if (n < minValue) {
                      return minValue;
                    }
                    if (n > maxValue) {
                      return maxValue;
                    }
                    return n;
                  }
                  function readRunId() {
                    try {
                      if (window.__polytrackGaRunId) {
                        var fromMarker = String(window.__polytrackGaRunId).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 40);
                        if (fromMarker) {
                          return fromMarker;
                        }
                      }
                      var params = new URLSearchParams(window.location.search);
                      var raw = params.get("gaRunId");
                      if (raw) {
                        var norm = String(raw).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 40);
                        if (norm) {
                          return norm;
                        }
                      }
                    } catch (err) {}
                    return "run1";
                  }

                  var existing = window.__pyGaLiveHelper;
                  if (existing && existing.version === 5 && typeof existing.configure === "function") {
                    existing.configure(trackName, penalties);
                    return { ok: true, reused: true, runId: existing.runId || "run1" };
                  }

                  var runId = readRunId();
                  var telemetryChannelName = "polytrack_ga_telemetry_v1_" + runId;
                  var controlChannelName = "polytrack_ga_control_v1_" + runId;
                  var storageKey = "polytrack_ga_telemetry_latest_v1_" + runId;
                  var listenerKey = "polytrack_ga_telemetry_listener_v1_" + runId;

                  var telemetryChannel = null;
                  var controlChannel = null;
                  try {
                    telemetryChannel = new BroadcastChannel(telemetryChannelName);
                  } catch (err) {
                    telemetryChannel = null;
                  }
                  try {
                    controlChannel = new BroadcastChannel(controlChannelName);
                  } catch (err) {
                    controlChannel = null;
                  }

                  var FEATURE_COUNT = 12;
                  var OUTPUT_COUNT = 5;
                  var GENOME_SIZE = OUTPUT_COUNT * (FEATURE_COUNT + 1);
                  var profileDefault = {
                    type: "set-telemetry-profile",
                    detailLevel: "full",
                    emitIntervalMs: 250,
                    controlMinIntervalMs: 30,
                    source: "python-ga-live",
                  };

                  var latestTelemetry = null;
                  var lastSeenStorageSeq = 0;
                  var playTimer = null;
                  var playLastFrame = -1;
                  var playbackState = {
                    active: false,
                    genome: null,
                    scale: 1.0,
                  };

                  var settings = {
                    trackProfile: "summer1",
                    fallY: -5.2,
                    hardFailY: -12.0,
                    fallEventPenalty: 52000,
                    fallFramePenalty: 4600,
                    fallDepthPenalty: 14000,
                    resetFramePenalty: 900,
                    stallFramePenalty: 24,
                    hardFailPenalty: 700000,
                    offTrackGraceFrames: 24,
                    offTrackAbortFrames: 520,
                  };

                  function configure(track, nextPenalties) {
                    var normalizedTrack = String(track || "summer1").toLowerCase();
                    settings.trackProfile = normalizedTrack;
                    settings.fallY = normalizedTrack === "summer1" ? -5.2 : -4.0;
                    settings.hardFailY = normalizedTrack === "summer1" ? -12.0 : -9.0;
                    if (nextPenalties && typeof nextPenalties === "object") {
                      settings.fallEventPenalty = clamp(
                        safeNumber(nextPenalties.fall_event_penalty, settings.fallEventPenalty),
                        0,
                        2000000
                      );
                      settings.fallFramePenalty = clamp(
                        safeNumber(nextPenalties.fall_frame_penalty, settings.fallFramePenalty),
                        0,
                        2000000
                      );
                      settings.fallDepthPenalty = clamp(
                        safeNumber(nextPenalties.fall_depth_penalty, settings.fallDepthPenalty),
                        0,
                        2000000
                      );
                      settings.resetFramePenalty = clamp(
                        safeNumber(nextPenalties.reset_frame_penalty, settings.resetFramePenalty),
                        0,
                        2000000
                      );
                      settings.stallFramePenalty = clamp(
                        safeNumber(nextPenalties.stall_frame_penalty, settings.stallFramePenalty),
                        0,
                        2000000
                      );
                      settings.hardFailPenalty = clamp(
                        safeNumber(nextPenalties.hard_fail_penalty, settings.hardFailPenalty),
                        0,
                        2000000
                      );
                    }
                  }

                  function handleBridgeMessage(data) {
                    if (!data || typeof data !== "object") {
                      return;
                    }
                    if (data.type === "telemetry") {
                      latestTelemetry = data;
                    } else if (data.type === "status" && !data.active) {
                      // Keep previous telemetry snapshot until a new active one arrives.
                    }
                  }

                  if (telemetryChannel) {
                    telemetryChannel.onmessage = function(event) {
                      handleBridgeMessage(event && event.data);
                    };
                  }
                  if (controlChannel) {
                    controlChannel.onmessage = function(event) {
                      handleBridgeMessage(event && event.data);
                    };
                  }

                  function readStorageSnapshot() {
                    var raw = null;
                    try {
                      raw = localStorage.getItem(storageKey);
                    } catch (err) {
                      return;
                    }
                    if (!raw) {
                      return;
                    }
                    var parsed = null;
                    try {
                      parsed = JSON.parse(raw);
                    } catch (err) {
                      return;
                    }
                    if (!parsed || typeof parsed !== "object") {
                      return;
                    }
                    var seq = safeNumber(parsed.seq, 0);
                    if (seq <= lastSeenStorageSeq) {
                      return;
                    }
                    lastSeenStorageSeq = seq;
                    if (parsed.message && typeof parsed.message === "object") {
                      handleBridgeMessage(parsed.message);
                    }
                  }

                  function sendListenerPing() {
                    var now = Date.now();
                    try {
                      localStorage.setItem(listenerKey, String(now));
                    } catch (err) {}
                    if (telemetryChannel) {
                      telemetryChannel.postMessage({
                        type: "listener-ping",
                        sentAt: now,
                        source: "python-ga-live",
                      });
                    }
                  }

                  function sendControl(message) {
                    if (!message || typeof message !== "object") {
                      return;
                    }
                    if (controlChannel) {
                      controlChannel.postMessage(message);
                    }
                    if (telemetryChannel) {
                      telemetryChannel.postMessage(message);
                    }
                  }

                  function requestEnsureControl() {
                    sendControl({
                      type: "ensure-control",
                      source: "python-ga-live",
                    });
                  }

                  function sendControlsState(controls, ttlMs) {
                    sendControl({
                      type: "set-controls",
                      controls: controls,
                      ttlMs: safeNumber(ttlMs, 180),
                      source: "python-ga-live",
                    });
                  }

                  function clearControls() {
                    sendControl({
                      type: "clear-controls",
                      source: "python-ga-live",
                    });
                  }

                  function pulseReset() {
                    // Faster reset path: pulse reset + two quick Tab key presses.
                    function dispatchTabPulse() {
                      try {
                        var evInit = {
                          bubbles: true,
                          cancelable: true,
                          key: "Tab",
                          code: "Tab",
                          keyCode: 9,
                          which: 9,
                        };
                        window.dispatchEvent(new KeyboardEvent("keydown", evInit));
                        window.dispatchEvent(new KeyboardEvent("keyup", evInit));
                      } catch (err) {}
                    }

                    sendControl({
                      type: "pulse-reset",
                      ttlMs: 90,
                      source: "python-ga-live",
                    });
                    dispatchTabPulse();
                    setTimeout(function() {
                      dispatchTabPulse();
                    }, 70);
                  }

                  function setProfileForScale(timeScale) {
                    var scale = clamp(safeNumber(timeScale, 1), 1, 30);
                    var emitInterval = Math.max(16, Math.round(45 / Math.max(1, scale * 0.85)));
                    var controlMin = Math.max(8, Math.round(20 / Math.max(1, scale * 0.7)));
                    sendControl({
                      type: "set-telemetry-profile",
                      detailLevel: "compact",
                      emitIntervalMs: emitInterval,
                      controlMinIntervalMs: controlMin,
                      source: "python-ga-live",
                    });
                  }

                  function setDefaultProfile() {
                    sendControl(profileDefault);
                  }

                  function sleep(ms) {
                    return new Promise(function(resolve) {
                      setTimeout(resolve, ms);
                    });
                  }

                  function safe(v, fallback) {
                    return typeof v === "number" && Number.isFinite(v) ? v : fallback;
                  }

                  function normalizeGenome(values) {
                    var source = Array.isArray(values) ? values : [];
                    var out = new Array(GENOME_SIZE);
                    for (var i = 0; i < GENOME_SIZE; i += 1) {
                      var value = safeNumber(source[i], 0);
                      out[i] = clamp(value, -3, 3);
                    }
                    return out;
                  }

                  function extractFeatures(car) {
                    var speedKmh = safe(car.speedKmh, 0);
                    var planarSpeed = safe(car.derived && car.derived.planarSpeedPerFrame, 0);
                    var checkpoint = safe(car.nextCheckpointIndex, 0);
                    var yaw = safe(car.yawRad, 0);
                    var contactCount = safe(car.wheels && car.wheels.contactCount, 0);
                    var skidAvg = safe(car.wheels && car.wheels.skidAverage, 0);
                    var suspLenAvg = safe(car.wheels && car.wheels.suspensionLengthAverage, 0);
                    var suspVelAvg = safe(car.wheels && car.wheels.suspensionVelocityAverage, 0);
                    var impulseSum = safe(car.collisions && car.collisions.impulseSum, 0);
                    var airborne = car.derived && car.derived.airborne ? 1 : 0;
                    var hasStarted = car.hasStarted ? 1 : 0;
                    return [
                      clamp(speedKmh / 320, -2, 2),
                      clamp(planarSpeed / 3, -2, 2),
                      clamp(checkpoint / 60, -2, 2),
                      Math.sin(yaw),
                      Math.cos(yaw),
                      clamp(contactCount / 4, -2, 2),
                      clamp(skidAvg, -2, 2),
                      clamp(suspLenAvg, -2, 2),
                      clamp(suspVelAvg, -2, 2),
                      clamp(impulseSum / 40, -2, 2),
                      airborne,
                      hasStarted,
                    ];
                  }

                  function policyControls(genome, car) {
                    var features = extractFeatures(car);
                    var stride = FEATURE_COUNT + 1;
                    var outputs = [0, 0, 0, 0, 0];
                    for (var o = 0; o < OUTPUT_COUNT; o += 1) {
                      var base = o * stride;
                      var sum = genome[base + FEATURE_COUNT];
                      for (var f = 0; f < FEATURE_COUNT; f += 1) {
                        sum += genome[base + f] * features[f];
                      }
                      outputs[o] = sum;
                    }
                    var rightScore = outputs[1];
                    var leftScore = outputs[3];
                    var right = rightScore > 0.2 && rightScore > leftScore + 0.02;
                    var left = leftScore > 0.2 && leftScore > rightScore + 0.02;
                    return {
                      up: outputs[0] > 0,
                      right: right,
                      down: outputs[2] > 0.65,
                      left: left,
                      reset: outputs[4] > 1.6,
                    };
                  }

                  function candidateMetrics() {
                    return {
                      frame: null,
                      speed: 0,
                      speedSamples: 0,
                      speedSum: 0,
                      avgSpeed: 0,
                      maxSpeed: 0,
                      maxCheckpoint: 0,
                      finishFrame: null,
                      collisionCost: 0,
                      airborneFrames: 0,
                      offTrackFrames: 0,
                      fallEvents: 0,
                      distanceTravelled: 0,
                      maxDistanceFromStart: 0,
                      startX: null,
                      startZ: null,
                      lastX: null,
                      lastZ: null,
                      minY: null,
                      hardFail: false,
                      resetFrames: 0,
                      stallFrames: 0,
                      wasOffTrack: false,
                      startedSeen: false,
                    };
                  }

                  function updateMetrics(metrics, car, controls) {
                    var frame = safe(car.frames, -1);
                    if (frame >= 0) {
                      metrics.frame = frame;
                    }

                    var speed = safe(car.speedKmh, 0);
                    metrics.speed = speed;
                    metrics.speedSum += speed;
                    metrics.speedSamples += 1;
                    metrics.avgSpeed = metrics.speedSamples > 0 ? metrics.speedSum / metrics.speedSamples : 0;
                    if (speed > metrics.maxSpeed) {
                      metrics.maxSpeed = speed;
                    }

                    var checkpoint = safe(car.nextCheckpointIndex, 0);
                    if (checkpoint > metrics.maxCheckpoint) {
                      metrics.maxCheckpoint = checkpoint;
                      metrics.stallFrames = 0;
                    } else if (speed < 12) {
                      metrics.stallFrames += 1;
                    }

                    if (car.finishFrames !== null && car.finishFrames !== undefined) {
                      var finishFrame = safe(car.finishFrames, null);
                      // Ignore stale finish markers unless checkpoint progress is near full lap.
                      if (finishFrame !== null && checkpoint >= 108) {
                        metrics.finishFrame = finishFrame;
                      }
                    }

                    var impulse = safe(car.collisions && car.collisions.impulseSum, 0);
                    if (impulse > 0) {
                      metrics.collisionCost += impulse;
                    }

                    if (car.derived && car.derived.airborne) {
                      metrics.airborneFrames += 1;
                    }

                    var positionY = safe(car.position && car.position.y, 0);
                    var positionX = safe(car.position && car.position.x, 0);
                    var positionZ = safe(car.position && car.position.z, 0);
                    if (metrics.startX === null || metrics.startZ === null) {
                      metrics.startX = positionX;
                      metrics.startZ = positionZ;
                    }
                    if (metrics.lastX !== null && metrics.lastZ !== null) {
                      var dx = positionX - metrics.lastX;
                      var dz = positionZ - metrics.lastZ;
                      var seg = Math.sqrt(dx * dx + dz * dz);
                      if (Number.isFinite(seg) && seg > 0 && seg < 80) {
                        metrics.distanceTravelled += seg;
                      }
                    }
                    metrics.lastX = positionX;
                    metrics.lastZ = positionZ;
                    var fromStartDx = positionX - safe(metrics.startX, positionX);
                    var fromStartDz = positionZ - safe(metrics.startZ, positionZ);
                    var fromStart = Math.sqrt(fromStartDx * fromStartDx + fromStartDz * fromStartDz);
                    if (Number.isFinite(fromStart) && fromStart > metrics.maxDistanceFromStart) {
                      metrics.maxDistanceFromStart = fromStart;
                    }
                    if (metrics.minY === null || positionY < metrics.minY) {
                      metrics.minY = positionY;
                    }

                    var isOffTrack = positionY < settings.fallY;
                    if (isOffTrack) {
                      metrics.offTrackFrames += 1;
                      if (!metrics.wasOffTrack) {
                        metrics.fallEvents += 1;
                      }
                      metrics.wasOffTrack = true;
                    } else {
                      metrics.wasOffTrack = false;
                    }

                    if (positionY < settings.hardFailY) {
                      metrics.hardFail = true;
                    }

                    if (controls && controls.reset) {
                      metrics.resetFrames += 1;
                    }

                    if (car.hasStarted) {
                      metrics.startedSeen = true;
                    }
                  }

                  function fitnessFromMetrics(metrics) {
                    var score = 0;
                    var checkpoint = Math.max(0, metrics.maxCheckpoint);
                    score += checkpoint * 17000;
                    score += Math.pow(checkpoint, 1.65) * 260;
                    if (checkpoint >= 55) {
                      score += (checkpoint - 55) * 3200;
                    }
                    score += metrics.distanceTravelled * 120;
                    score += metrics.maxDistanceFromStart * 220;
                    score += metrics.avgSpeed * 110;
                    score += metrics.maxSpeed * 24;
                    score -= metrics.collisionCost * 7.5;
                    score -= metrics.airborneFrames * 1.2;
                    var offTrackPenaltyFrames = Math.max(0, metrics.offTrackFrames - settings.offTrackGraceFrames);
                    score -= offTrackPenaltyFrames * settings.fallFramePenalty;
                    score -= metrics.fallEvents * settings.fallEventPenalty;
                    score -= metrics.resetFrames * settings.resetFramePenalty;
                    score -= metrics.stallFrames * settings.stallFramePenalty;
                    if (metrics.startedSeen) {
                      score += 800;
                    }
                    if (metrics.finishFrame !== null) {
                      score += 350000;
                      score -= metrics.finishFrame * 70;
                    }
                    if (metrics.minY !== null && metrics.minY < settings.fallY) {
                      score -= (settings.fallY - metrics.minY) * settings.fallDepthPenalty;
                    }
                    if (metrics.hardFail) {
                      score -= settings.hardFailPenalty;
                    }
                    return score;
                  }

                  async function waitForActiveTelemetry(timeoutMs) {
                    var end = Date.now() + timeoutMs;
                    while (Date.now() < end) {
                      sendListenerPing();
                      requestEnsureControl();
                      readStorageSnapshot();
                      var controlReady = false;
                      if (latestTelemetry && Object.prototype.hasOwnProperty.call(latestTelemetry, "controlReady")) {
                        controlReady = !!latestTelemetry.controlReady;
                      }
                      if (
                        latestTelemetry &&
                        latestTelemetry.type === "telemetry" &&
                        latestTelemetry.active &&
                        controlReady &&
                        Array.isArray(latestTelemetry.cars) &&
                        latestTelemetry.cars.length > 0
                      ) {
                        return true;
                      }
                      await sleep(80);
                    }
                    return false;
                  }

                  async function evaluate(genomeValues, evalMsIn, timeScaleIn) {
                    var genome = normalizeGenome(genomeValues);
                    var scale = clamp(safeNumber(timeScaleIn, 1), 1, 30);
                    // Real telemetry mode runs at game wall-clock speed.
                    // Keep evaluation horizon in real milliseconds; do not divide by scale.
                    var evalMs = Math.max(450, Math.round(safeNumber(evalMsIn, 6000)));
                    var loopSleepMs = Math.max(3, Math.round(10 / scale));

                    stopPlayback();
                    setProfileForScale(scale);
                    sendListenerPing();
                    requestEnsureControl();
                    readStorageSnapshot();
                    var ready = await waitForActiveTelemetry(30000);
                    if (!ready) {
                      clearControls();
                      setDefaultProfile();
                      return { error: "telemetry-timeout" };
                    }

                    pulseReset();
                    // Give reset enough wall-clock time to settle before driving.
                    await sleep(140);
                    clearControls();
                    requestEnsureControl();
                    await sleep(180);

                    var metrics = candidateMetrics();
                    var endTick = Date.now() + evalMs;
                    var lastFrame = -1;
                    var evalStartedAt = Date.now();

                    while (Date.now() < endTick) {
                      sendListenerPing();
                      requestEnsureControl();
                      readStorageSnapshot();
                      var message = latestTelemetry;
                      if (
                        message &&
                        message.type === "telemetry" &&
                        message.active &&
                        (!Object.prototype.hasOwnProperty.call(message, "controlReady") || !!message.controlReady) &&
                        Array.isArray(message.cars) &&
                        message.cars.length > 0
                      ) {
                        var car = message.cars[0];
                        var frame = safe(car.frames, -1);
                        if (frame !== lastFrame) {
                          lastFrame = frame;
                          var controls = policyControls(genome, car);
                          sendControlsState(controls, 180);
                          updateMetrics(metrics, car, controls);
                          if (
                            metrics.finishFrame !== null ||
                            metrics.hardFail ||
                            metrics.offTrackFrames > settings.offTrackAbortFrames
                          ) {
                            break;
                          }
                        }
                      }
                      await sleep(loopSleepMs);
                    }

                    clearControls();
                    setDefaultProfile();
                    metrics.fitness = fitnessFromMetrics(metrics);
                    var elapsedMs = Math.max(0, Date.now() - evalStartedAt);
                    if (
                      elapsedMs < Math.max(1200, Math.round(evalMs * 0.45)) &&
                      metrics.maxCheckpoint <= 3 &&
                      metrics.avgSpeed > 150 &&
                      metrics.fallEvents === 0 &&
                      metrics.offTrackFrames === 0 &&
                      metrics.resetFrames === 0
                    ) {
                      return {
                        error: "suspect-nonrace-telemetry",
                        elapsedMs: elapsedMs,
                        maxCheckpoint: metrics.maxCheckpoint,
                        avgSpeed: metrics.avgSpeed,
                        controlReady:
                          !!(latestTelemetry && Object.prototype.hasOwnProperty.call(latestTelemetry, "controlReady")
                            ? latestTelemetry.controlReady
                            : false),
                        controlCarId:
                          latestTelemetry && typeof latestTelemetry.controlCarId === "number"
                            ? latestTelemetry.controlCarId
                            : null,
                        selectedCarId:
                          latestTelemetry && typeof latestTelemetry.selectedCarId === "number"
                            ? latestTelemetry.selectedCarId
                            : null,
                      };
                    }
                    return {
                      elapsedMs: elapsedMs,
                      frame: metrics.frame,
                      maxCheckpoint: metrics.maxCheckpoint,
                      finishFrame: metrics.finishFrame,
                      avgSpeed: metrics.avgSpeed,
                      maxSpeed: metrics.maxSpeed,
                      collisionCost: metrics.collisionCost,
                      airborneFrames: metrics.airborneFrames,
                      offTrackFrames: metrics.offTrackFrames,
                      fallEvents: metrics.fallEvents,
                      distanceTravelled: metrics.distanceTravelled,
                      maxDistanceFromStart: metrics.maxDistanceFromStart,
                      minY: metrics.minY,
                      hardFail: metrics.hardFail,
                      resetFrames: metrics.resetFrames,
                      stallFrames: metrics.stallFrames,
                      controlReady:
                        !!(latestTelemetry && Object.prototype.hasOwnProperty.call(latestTelemetry, "controlReady")
                          ? latestTelemetry.controlReady
                          : false),
                      controlCarId:
                        latestTelemetry && typeof latestTelemetry.controlCarId === "number"
                          ? latestTelemetry.controlCarId
                          : null,
                      selectedCarId:
                        latestTelemetry && typeof latestTelemetry.selectedCarId === "number"
                          ? latestTelemetry.selectedCarId
                          : null,
                      fitness: metrics.fitness,
                    };
                  }

                  function stopPlayback() {
                    if (playTimer !== null) {
                      try {
                        clearInterval(playTimer);
                      } catch (err) {}
                      playTimer = null;
                    }
                    playbackState.active = false;
                    playbackState.genome = null;
                    playLastFrame = -1;
                    clearControls();
                    setDefaultProfile();
                  }

                  function startPlayback(genomeValues, timeScaleIn) {
                    var genome = normalizeGenome(genomeValues);
                    var scale = clamp(safeNumber(timeScaleIn, 4), 1, 30);
                    stopPlayback();
                    playbackState.active = true;
                    playbackState.genome = genome;
                    playbackState.scale = scale;
                    playLastFrame = -1;
                    setProfileForScale(scale);
                    sendListenerPing();
                    requestEnsureControl();
                    pulseReset();
                    setTimeout(function() {
                      clearControls();
                    }, Math.max(25, Math.round(120 / scale)));

                    var loopMs = Math.max(9, Math.round(30 / Math.max(1, scale * 0.6)));
                    playTimer = setInterval(function() {
                      if (!playbackState.active || !playbackState.genome) {
                        return;
                      }
                      sendListenerPing();
                      requestEnsureControl();
                      readStorageSnapshot();
                      var message = latestTelemetry;
                      if (
                        !message ||
                        message.type !== "telemetry" ||
                        !message.active ||
                        !Array.isArray(message.cars) ||
                        message.cars.length === 0
                      ) {
                        return;
                      }
                      var car = message.cars[0];
                      var frame = safe(car.frames, -1);
                      if (frame === playLastFrame) {
                        return;
                      }
                      playLastFrame = frame;
                      var controls = policyControls(playbackState.genome, car);
                      sendControlsState(controls, 180);
                    }, loopMs);

                    return {
                      ok: true,
                      runId: runId,
                      intervalMs: loopMs,
                    };
                  }

                  configure(trackName, penalties);
                  window.__pyGaLiveHelper = {
                    version: 5,
                    runId: runId,
                    configure: configure,
                    evaluate: evaluate,
                    startPlayback: startPlayback,
                    stopPlayback: stopPlayback,
                    isPlaying: function() {
                      return !!playbackState.active;
                    },
                  };

                  return { ok: true, reused: false, runId: runId };
                })(arguments[0], arguments[1]);
                """,
                track,
                penalties,
            )
            return isinstance(result, dict) and bool(result.get("ok", False))
        except Exception:
            return False

    def evaluate_genome_live(
        self,
        *,
        run_id: str,
        genome: list[float],
        eval_ms: int,
        time_scale: float,
        track: str,
        penalties: dict[str, float],
        ensure_started: bool = False,
    ) -> dict[str, object] | None:
        run = self.runs.get(run_id)
        if run is None:
            return None
        driver = self._driver_for_run(run_id)
        if driver is None:
            return None
        with self.live_eval_counts_lock:
            eval_idx = int(self.live_eval_counts.get(run_id, 0)) + 1
            self.live_eval_counts[run_id] = eval_idx
        log_eval = eval_idx <= 3 or (eval_idx % 25 == 0)

        if ensure_started:
            try:
                self._auto_start_track_in_window(
                    driver=driver,
                    track=track,
                    timeout_s=18.0,
                    run_id=run_id,
                )
            except Exception:
                pass

        helper_ready = False
        started_at = time.time()
        if log_eval:
            self.logger(
                f"{run_id}: live eval #{eval_idx} start "
                f"(eval_ms={int(max(350, eval_ms))}, time_scale={float(max(1.0, time_scale)):.2f})"
            )
        for attempt in range(1, 6):
            if self._ensure_live_policy_helper(driver=driver, track=track, penalties=penalties):
                helper_ready = True
                break
            time.sleep(0.20 * attempt)
        if not helper_ready:
            elapsed = time.time() - started_at
            self.logger(f"{run_id}: failed to install live policy helper (after {elapsed:.2f}s)")
            return None

        # Async script can spend time waiting for active telemetry + evaluation loop.
        # Use non-blocking start+poll so one long async script timeout cannot kill training.
        eval_horizon_s = float(max(600, int(eval_ms))) / 1000.0
        hard_timeout_s = max(35.0, eval_horizon_s + 20.0)
        eval_token = f"pyga_{run_id}_{int(time.time() * 1000)}_{eval_idx}"

        try:
            kickoff = driver.execute_script(
                """
                var genome = arguments[0];
                var evalMs = arguments[1];
                var timeScale = arguments[2];
                var token = arguments[3];
                if (!window.__pyGaLiveHelper || typeof window.__pyGaLiveHelper.evaluate !== "function") {
                  return { ok: false, error: "helper-missing" };
                }
                var store = window.__pyGaLiveEvalStore || (window.__pyGaLiveEvalStore = {});
                store[token] = {
                  ready: false,
                  result: null,
                  startedAt: Date.now(),
                };
                Promise.resolve()
                  .then(function() {
                    return window.__pyGaLiveHelper.evaluate(genome, evalMs, timeScale);
                  })
                  .then(function(res) {
                    var slot = store[token];
                    if (!slot) {
                      return;
                    }
                    slot.ready = true;
                    slot.result = (res && typeof res === "object") ? res : { error: "empty-result" };
                  })
                  .catch(function(err) {
                    var slot = store[token];
                    if (!slot) {
                      return;
                    }
                    slot.ready = true;
                    slot.result = { error: String((err && err.message) ? err.message : err) };
                  });
                return { ok: true, token: token };
                """,
                genome,
                int(max(350, eval_ms)),
                float(max(1.0, time_scale)),
                eval_token,
            )
        except Exception as err:
            elapsed = time.time() - started_at
            self.logger(f"{run_id}: live evaluation kickoff failed after {elapsed:.2f}s: {err}")
            return None

        if not isinstance(kickoff, dict) or not bool(kickoff.get("ok", False)):
            elapsed = time.time() - started_at
            reason = kickoff.get("error") if isinstance(kickoff, dict) else "invalid-kickoff-payload"
            self.logger(f"{run_id}: live evaluation kickoff rejected after {elapsed:.2f}s: {reason}")
            return None

        result: dict[str, object] | None = None
        poll_every_s = 0.20
        last_pending_log = 0.0
        while True:
            elapsed = time.time() - started_at
            if elapsed >= hard_timeout_s:
                break
            try:
                poll_state = driver.execute_script(
                    """
                    var token = arguments[0];
                    var store = window.__pyGaLiveEvalStore;
                    if (!store || !store[token]) {
                      return { state: "missing" };
                    }
                    var slot = store[token];
                    if (slot.ready) {
                      var out = slot.result;
                      delete store[token];
                      return { state: "done", result: out };
                    }
                    return {
                      state: "pending",
                      ageMs: Math.max(0, Date.now() - (slot.startedAt || Date.now())),
                      visibility: (document && document.visibilityState) ? document.visibilityState : "unknown",
                    };
                    """,
                    eval_token,
                )
            except Exception as err:
                self.logger(f"{run_id}: live evaluation poll failed after {elapsed:.2f}s: {err}")
                return None

            if isinstance(poll_state, dict):
                state = str(poll_state.get("state", ""))
                if state == "done":
                    maybe_result = poll_state.get("result")
                    if isinstance(maybe_result, dict):
                        result = maybe_result
                    break
                if state == "missing":
                    self.logger(f"{run_id}: live evaluation slot missing after {elapsed:.2f}s")
                    return None
                if state == "pending" and (log_eval and (elapsed - last_pending_log >= 12.0)):
                    age_ms = float(poll_state.get("ageMs", 0.0)) if isinstance(poll_state.get("ageMs"), (int, float)) else 0.0
                    visibility = str(poll_state.get("visibility", "unknown"))
                    self.logger(
                        f"{run_id}: live eval #{eval_idx} pending ({elapsed:.1f}s elapsed, {age_ms/1000.0:.1f}s in-page, visibility={visibility})"
                    )
                    last_pending_log = elapsed
            elif log_eval and (elapsed - last_pending_log >= 12.0):
                self.logger(f"{run_id}: live eval #{eval_idx} pending ({elapsed:.1f}s elapsed)")
                last_pending_log = elapsed

            time.sleep(poll_every_s)

        if result is None:
            diagnostic: dict[str, object] | None = None
            storage_key = f"polytrack_ga_telemetry_latest_v1_{run_id}"
            try:
                diagnostic_payload = driver.execute_script(
                    """
                    var storageKey = arguments[0];
                    var token = arguments[1];
                    var raw = null;
                    var parsed = null;
                    try {
                      raw = localStorage.getItem(storageKey);
                      parsed = raw ? JSON.parse(raw) : null;
                    } catch (err) {
                      parsed = null;
                    }
                    var message = parsed && parsed.message && typeof parsed.message === "object" ? parsed.message : null;
                    var store = window.__pyGaLiveEvalStore || null;
                    var slot = store ? store[token] : null;
                    return {
                      visibility: (document && document.visibilityState) ? document.visibilityState : "unknown",
                      hasHelper: !!window.__pyGaLiveHelper,
                      hasSlot: !!slot,
                      slotAgeMs: slot && slot.startedAt ? Math.max(0, Date.now() - slot.startedAt) : null,
                      telemetrySeq: parsed && parsed.seq ? Number(parsed.seq) : null,
                      telemetryType: message && message.type ? String(message.type) : null,
                      telemetryActive: !!(message && message.active),
                      telemetryCars: (message && Array.isArray(message.cars)) ? message.cars.length : null,
                      url: String((window && window.location && window.location.href) || ""),
                    };
                    """,
                    storage_key,
                    eval_token,
                )
                if isinstance(diagnostic_payload, dict):
                    diagnostic = diagnostic_payload
            except Exception:
                diagnostic = None
            try:
                driver.execute_script(
                    """
                    var token = arguments[0];
                    var store = window.__pyGaLiveEvalStore;
                    if (store && store[token]) {
                      delete store[token];
                    }
                    """,
                    eval_token,
                )
            except Exception:
                pass
            elapsed = time.time() - started_at
            self.logger(
                f"{run_id}: live evaluation hard-timeout after {elapsed:.2f}s "
                f"(limit {hard_timeout_s:.2f}s, diag={diagnostic})"
            )
            self._set_run_state(
                run_id,
                status="error",
                detail="Live evaluation timeout (map/telemetry may be inactive)",
            )
            return None

        if not isinstance(result, dict):
            elapsed = time.time() - started_at
            self.logger(f"{run_id}: live evaluation returned invalid payload after {elapsed:.2f}s")
            return None
        if isinstance(result.get("error"), str) and result.get("error"):
            elapsed = time.time() - started_at
            err_text = str(result.get("error"))
            if err_text == "suspect-nonrace-telemetry":
                self.logger(
                    f"{run_id}: live evaluation rejected non-race telemetry after {elapsed:.2f}s "
                    f"(cp={result.get('maxCheckpoint')}, avgSpeed={result.get('avgSpeed')}, "
                    f"controlReady={result.get('controlReady')}, controlCarId={result.get('controlCarId')}, "
                    f"selectedCarId={result.get('selectedCarId')})"
                )
            else:
                self.logger(f"{run_id}: live evaluation error after {elapsed:.2f}s: {err_text}")
            return None
        elapsed = time.time() - started_at
        if log_eval or elapsed >= 20.0:
            cp = int(result.get("maxCheckpoint", 0)) if isinstance(result.get("maxCheckpoint"), (int, float)) else 0
            ctrl_ready = result.get("controlReady")
            ctrl_car = result.get("controlCarId")
            sel_car = result.get("selectedCarId")
            self.logger(
                f"{run_id}: live eval #{eval_idx} done in {elapsed:.2f}s "
                f"(maxCheckpoint={cp}, controlReady={ctrl_ready}, controlCarId={ctrl_car}, selectedCarId={sel_car})"
            )
        return result

    def start_live_best_playback(
        self,
        *,
        run_id: str,
        genome: list[float],
        track: str,
        time_scale: float,
        penalties: dict[str, float],
    ) -> bool:
        run = self.runs.get(run_id)
        if run is None:
            return False
        driver = self._driver_for_run(run_id)
        if driver is None:
            return False

        # Ensure the run is actually on an active map before starting replay.
        ready, snapshot = self._wait_for_bridge_active_map(driver=driver, timeout_s=2.0)
        if not ready:
            try:
                self._auto_start_track_in_window(
                    driver=driver,
                    track=track,
                    timeout_s=12.0,
                    run_id=run_id,
                )
            except Exception:
                pass
            ready, snapshot = self._wait_for_bridge_active_map(driver=driver, timeout_s=6.0)
        if not ready:
            self.logger(f"{run_id}: replay start aborted, map telemetry not active (diag={snapshot})")
            return False

        if not self._ensure_live_policy_helper(driver=driver, track=track, penalties=penalties):
            self.logger(f"{run_id}: failed to install live policy helper for playback")
            return False

        try:
            result = driver.execute_script(
                """
                if (!window.__pyGaLiveHelper || typeof window.__pyGaLiveHelper.startPlayback !== "function") {
                  return { ok: false, reason: "helper-missing" };
                }
                return window.__pyGaLiveHelper.startPlayback(arguments[0], arguments[1]);
                """,
                genome,
                float(max(1.0, time_scale)),
            )
        except Exception as err:
            self.logger(f"{run_id}: failed to start live playback: {err}")
            return False

        ok = isinstance(result, dict) and bool(result.get("ok", False))
        if not ok:
            self.logger(f"{run_id}: live playback rejected: {result}")
            return False

        # Verify replay is truly running and telemetry is alive.
        verify_deadline = time.time() + 4.5
        last_state: dict[str, object] | None = None
        first_frame: int | None = None
        frame_advanced = False
        replay_confirmed = False
        while time.time() < verify_deadline:
            try:
                state = driver.execute_script(
                    """
                    var runId = arguments[0];
                    var storageKey = "polytrack_ga_telemetry_latest_v1_" + runId;
                    var playing = !!(
                      window.__pyGaLiveHelper &&
                      typeof window.__pyGaLiveHelper.isPlaying === "function" &&
                      window.__pyGaLiveHelper.isPlaying()
                    );
                    var payload = null;
                    try {
                      payload = JSON.parse(localStorage.getItem(storageKey) || "null");
                    } catch (err) {
                      payload = null;
                    }
                    var msg = payload && payload.message && typeof payload.message === "object" ? payload.message : null;
                    var cars = msg && Array.isArray(msg.cars) ? msg.cars : [];
                    var frame = null;
                    if (cars.length > 0 && typeof cars[0].frames === "number" && isFinite(cars[0].frames)) {
                      frame = Number(cars[0].frames);
                    }
                    var controlReady = !!(
                      msg &&
                      (!Object.prototype.hasOwnProperty.call(msg, "controlReady") || msg.controlReady)
                    );
                    return {
                      playing: playing,
                      active: !!(msg && msg.type === "telemetry" && msg.active),
                      cars: cars.length,
                      frame: frame,
                      controlReady: controlReady,
                    };
                    """,
                    run_id,
                )
            except Exception:
                state = None
            if isinstance(state, dict):
                last_state = state
                playing = bool(state.get("playing", False))
                active = bool(state.get("active", False))
                cars = int(state.get("cars", 0)) if isinstance(state.get("cars"), (int, float)) else 0
                control_ready = bool(state.get("controlReady", False))
                frame_raw = state.get("frame")
                frame_now = int(frame_raw) if isinstance(frame_raw, (int, float)) else None
                if frame_now is not None:
                    if first_frame is None:
                        first_frame = frame_now
                    elif frame_now != first_frame:
                        frame_advanced = True
                if playing and active and cars > 0 and control_ready and (frame_now is not None or frame_advanced):
                    replay_confirmed = True
                    break
            time.sleep(0.22)

        if not replay_confirmed:
            try:
                driver.execute_script(
                    """
                    if (window.__pyGaLiveHelper && typeof window.__pyGaLiveHelper.stopPlayback === "function") {
                      window.__pyGaLiveHelper.stopPlayback();
                    }
                    """,
                )
            except Exception:
                pass
            self.logger(f"{run_id}: live playback did not become active (state={last_state})")
            return False

        self._set_run_state(
            run_id,
            progress_pct=100.0,
            status="best-live",
            detail=f"Playing current best policy live on {track}",
        )
        return True

    def stop_live_best_playback(self, *, run_id: str) -> bool:
        driver = self._driver_for_run(run_id)
        if driver is None:
            return False
        try:
            result = driver.execute_script(
                """
                if (!window.__pyGaLiveHelper || typeof window.__pyGaLiveHelper.stopPlayback !== "function") {
                  return { ok: false, reason: "helper-missing" };
                }
                window.__pyGaLiveHelper.stopPlayback();
                return { ok: true };
                """
            )
        except Exception as err:
            self.logger(f"{run_id}: failed to stop live playback: {err}")
            return False
        ok = isinstance(result, dict) and bool(result.get("ok", False))
        if ok and run_id in self.runs:
            self._set_run_state(
                run_id,
                status="ready",
                detail="Live best playback stopped",
            )
        return ok

    def stop_all(self) -> None:
        for run_id, driver in list(self.selenium_drivers.items()):
            try:
                driver.quit()
            except Exception:
                pass
            self.logger(f"Closed {run_id} (selenium)")
        self.selenium_drivers.clear()
        self.live_eval_counts.clear()

        for run_id, run in list(self.runs.items()):
            proc = run.process
            if proc is not None:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                        proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

            if run.profile_dir:
                shutil.rmtree(run.profile_dir, ignore_errors=True)

            self.logger(f"Closed {run_id}")

        self.runs.clear()

    def _launch_with_selenium(
        self,
        *,
        spec: BrowserSpec,
        track: str,
        urls: list[tuple[str, str]],
        auto_start_track: bool,
        headless_workers: bool,
    ) -> list[RunWindow]:
        if webdriver is None:
            raise RuntimeError("Selenium WebDriver is unavailable")

        launched: list[RunWindow] = []
        for idx, (run_id, url) in enumerate(urls):
            _ = idx
            launch_url = url
            is_headless = bool(headless_workers and self._is_worker_run(run_id))
            profile_dir = tempfile.mkdtemp(prefix=f"polytrack_selenium_{run_id}_")
            use_edge_driver = bool(
                spec.name == "edge"
                and hasattr(webdriver, "Edge")
                and hasattr(webdriver, "EdgeOptions")
            )
            if use_edge_driver:
                options = webdriver.EdgeOptions()
                try:
                    setattr(options, "use_chromium", True)
                except Exception:
                    pass
            else:
                options = webdriver.ChromeOptions()
            options.binary_location = spec.executable
            options.add_argument(f"--user-data-dir={profile_dir}")
            options.add_argument("--autoplay-policy=no-user-gesture-required")
            options.add_argument("--mute-audio")
            options.add_argument("--disable-background-timer-throttling")
            options.add_argument("--disable-renderer-backgrounding")
            options.add_argument("--disable-backgrounding-occluded-windows")
            options.add_argument("--no-default-browser-check")
            options.add_argument("--no-first-run")
            options.add_argument("--window-size=1280,860")
            if is_headless:
                # Keep one visual main run and run workers without UI load.
                options.add_argument("--headless=new")
                options.add_argument("--disable-gpu")
            else:
                col = idx % 4
                row = idx // 4
                x_pos = 28 + col * 420
                y_pos = 80 + row * 320
                options.add_argument(f"--window-position={x_pos},{y_pos}")

            # Keep Selenium-run browser stable across environments.
            try:
                options.add_experimental_option("excludeSwitches", ["enable-automation"])
                options.add_experimental_option("useAutomationExtension", False)
            except Exception:
                pass

            try:
                if use_edge_driver:
                    driver = webdriver.Edge(options=options)
                else:
                    driver = webdriver.Chrome(options=options)
                driver.get(launch_url)
                handle = driver.current_window_handle
                self.selenium_drivers[run_id] = driver
            except Exception as err:
                shutil.rmtree(profile_dir, ignore_errors=True)
                self.logger(f"{run_id}: selenium launch failed: {err}")
                continue

            run = RunWindow(
                run_id=run_id,
                process=None,
                profile_dir=profile_dir,
                launched_at=time.time(),
                url=launch_url,
                window_handle=handle,
                headless=is_headless,
                status="launched",
                progress_pct=52.0,
                detail="Browser launched and page loaded",
            )
            launched.append(run)
            self.runs[run_id] = run

        if auto_start_track:
            start_results: dict[str, bool] = {}
            start_lock = threading.Lock()
            starter_threads: list[tuple[str, threading.Thread]] = []

            def run_starter(run: RunWindow) -> None:
                driver = self.selenium_drivers.get(run.run_id)
                self._set_run_state(run.run_id, progress_pct=76.0, status="starting", detail=f"Starting {track}")
                ok = self._auto_start_track_in_window(
                    driver=driver,
                    track=track,
                    timeout_s=18.0,
                    run_id=run.run_id,
                )
                with start_lock:
                    start_results[run.run_id] = bool(ok)

            for run in launched:
                if run.headless:
                    self._set_run_state(
                        run.run_id,
                        progress_pct=100.0,
                        status="ready",
                        detail="Headless worker launched (no UI map click required)",
                    )
                    continue
                thread = threading.Thread(target=run_starter, args=(run,), daemon=True)
                starter_threads.append((run.run_id, thread))
                thread.start()

            for run_id, thread in starter_threads:
                thread.join(timeout=60.0)
                if thread.is_alive():
                    with start_lock:
                        start_results[run_id] = False
                    self.logger(f"{run_id}: auto-start thread timeout")

            for run in launched:
                if run.headless:
                    continue
                ok = bool(start_results.get(run.run_id, False))
                if ok:
                    self._set_run_state(run.run_id, progress_pct=100.0, status="ready", detail=f"{track} started")
                    self.logger(f"{run.run_id}: auto-started {track}")
                else:
                    self._set_run_state(
                        run.run_id,
                        progress_pct=100.0,
                        status="manual",
                        detail=f"Window launched; auto-start failed for {track} (manual start required)",
                    )
                    self.logger(f"{run.run_id}: auto-start failed, manual start may be required")
        else:
            for run in launched:
                self._set_run_state(
                    run.run_id,
                    progress_pct=64.0,
                    status="waiting",
                    detail="Waiting for manual Play/start",
                )

        # Put clear instructions on the primary run window.
        if launched:
            main_run = next((run for run in launched if not run.headless), launched[0])
            main_driver = self.selenium_drivers.get(main_run.run_id)
            self._inject_browser_instructions(driver=main_driver, track=track)
            self._set_run_state(
                main_run.run_id,
                status="main-ready",
                detail=f"Main instance ready on {track}",
            )

        return launched

    def _launch_with_subprocess(
        self,
        *,
        spec: BrowserSpec | None,
        urls: list[tuple[str, str]],
        headless_workers: bool,
    ) -> list[RunWindow]:
        launched: list[RunWindow] = []

        for idx, (run_id, url) in enumerate(urls):
            _ = idx
            is_headless = bool(headless_workers and self._is_worker_run(run_id))
            if spec is None:
                if is_headless:
                    self.logger(f"{run_id}: default-browser mode cannot run headless worker; skipped")
                    continue
                webbrowser.open(url, new=1)
                run = RunWindow(
                    run_id=run_id,
                    process=None,
                    profile_dir=None,
                    launched_at=time.time(),
                    url=url,
                    headless=False,
                    status="launched",
                    progress_pct=60.0,
                    detail="Launched in default browser",
                )
                launched.append(run)
                self.runs[run_id] = run
                continue

            profile_dir = tempfile.mkdtemp(prefix=f"polytrack_{run_id}_")
            if spec.chromium_family:
                if is_headless:
                    cmd = [
                        spec.executable,
                        f"--user-data-dir={profile_dir}",
                        "--no-first-run",
                        "--no-default-browser-check",
                        "--disable-background-timer-throttling",
                        "--disable-renderer-backgrounding",
                        "--disable-backgrounding-occluded-windows",
                        "--disable-sync",
                        "--mute-audio",
                        "--autoplay-policy=no-user-gesture-required",
                        "--disable-features=TranslateUI,MediaRouter",
                        "--headless=new",
                        "--disable-gpu",
                        url,
                    ]
                else:
                    cmd = [spec.executable, *chromium_flags(profile_dir, idx), url]
            elif spec.name == "firefox":
                cmd = [
                    spec.executable,
                    "-no-remote",
                    "-profile",
                    profile_dir,
                ]
                if is_headless:
                    cmd.append("-headless")
                else:
                    cmd.append("-new-window")
                cmd.append(url)
            else:
                cmd = [spec.executable, url]
                if is_headless:
                    self.logger(f"{run_id}: browser does not support explicit headless mode; launched visible")
                    is_headless = False

            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            run = RunWindow(
                run_id=run_id,
                process=proc,
                profile_dir=profile_dir,
                launched_at=time.time(),
                url=url,
                headless=is_headless,
                status="launched",
                progress_pct=58.0 if is_headless else 62.0,
                detail=("Headless worker launched" if is_headless else "Visible instance launched"),
            )
            launched.append(run)
            self.runs[run_id] = run

        return launched

    def launch_runs(
        self,
        *,
        base_url: str,
        browser_choice: str,
        track: str,
        run_count: int,
        auto_start_track: bool,
        headless_workers: bool,
    ) -> list[RunWindow]:
        self.stop_all()

        spec = resolve_browser_spec(browser_choice)
        if browser_choice != "default" and spec is None:
            self.logger("Requested browser not found. Falling back to default browser.")

        cache_bust = int(time.time() * 1000)
        urls: list[tuple[str, str]] = []

        for idx in range(run_count):
            run_id = f"run{idx + 1}"
            query = {
                "v": str(cache_bust),
                "gaRunId": run_id,
                "gaTrack": track,
                "gaAutoStart": "1" if auto_start_track else "0",
            }
            url = f"{base_url}/index.html?{urllib.parse.urlencode(query)}"
            urls.append((run_id, url))

        if self._supports_selenium_launch(spec):
            try:
                if headless_workers and len(urls) > 1:
                    main_url = [urls[0]]
                    worker_urls = urls[1:]

                    launched_main = self._launch_with_selenium(
                        spec=spec,  # type: ignore[arg-type]
                        track=track,
                        urls=main_url,
                        auto_start_track=auto_start_track,
                        headless_workers=False,
                    )
                    launched_workers = self._launch_with_subprocess(
                        spec=spec,  # type: ignore[arg-type]
                        urls=worker_urls,
                        headless_workers=True,
                    )

                    for run in launched_workers:
                        self._set_run_state(
                            run.run_id,
                            progress_pct=100.0,
                            status="ready",
                            detail=f"Headless worker ready for {track}",
                        )
                    return launched_main + launched_workers

                return self._launch_with_selenium(
                    spec=spec,  # type: ignore[arg-type]
                    track=track,
                    urls=urls,
                    auto_start_track=auto_start_track,
                    headless_workers=headless_workers,
                )
            except Exception as err:
                self.logger(f"Selenium launch failed: {err}. Falling back to direct browser launch.")
                self.stop_all()

        if auto_start_track:
            self.logger(
                "Auto-start requires Selenium with Chromium/Edge. Current launch path cannot auto-click map UI."
            )

        return self._launch_with_subprocess(spec=spec, urls=urls, headless_workers=headless_workers)

    def running_count(self) -> int:
        alive = 0
        for run_id in self.selenium_drivers.keys():
            if run_id in self.runs:
                alive += 1

        for run in self.runs.values():
            if run.run_id in self.selenium_drivers:
                continue
            if run.process is None:
                alive += 1
            elif run.process.poll() is None:
                alive += 1
        return alive

    def has_visible_run(self) -> bool:
        for run in self.runs.values():
            if run.headless:
                continue
            if self._run_alive(run):
                return True
        return False

    def get_instance_progress_rows(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        main_run_id = self.pick_main_run_id()

        for run_id in sorted(self.runs.keys()):
            run = self.runs[run_id]
            alive = self._run_alive(run)
            if not alive and run.status != "closed":
                run.status = "closed"
                run.detail = "Instance exited"
                run.updated_at = time.time()

            if run_id == main_run_id:
                mode = "main"
            else:
                mode = "headless" if run.headless else "visible"

            rows.append(
                {
                    "run_id": run_id,
                    "mode": mode,
                    "status": run.status,
                    "progress_pct": float(run.progress_pct),
                    "detail": run.detail,
                    "alive": alive,
                }
            )

        return rows


# =============================
# GA core (Python-native)
# =============================


@dataclass
class GAConfig:
    population: int = 36
    generations: int = 40
    endless_mode: bool = False
    real_mode: bool = True
    eval_seconds: float = 10.0
    time_scale: float = 3.0
    mutation_rate: float = 0.08
    mutation_sigma: float = 0.22
    elites: int = 2

    fall_event_penalty: float = 14000.0
    fall_frame_penalty: float = 220.0
    fall_depth_penalty: float = 3200.0
    reset_frame_penalty: float = 160.0
    stall_frame_penalty: float = 8.0
    hard_fail_penalty: float = 150000.0

    def normalized(self) -> "GAConfig":
        cfg = GAConfig(**asdict(self))

        cfg.population = max(4, min(256, int(round(cfg.population))))
        cfg.generations = max(1, min(5000, int(round(cfg.generations))))
        cfg.endless_mode = bool(cfg.endless_mode)
        cfg.real_mode = bool(cfg.real_mode)
        cfg.eval_seconds = max(1.0, min(120.0, float(cfg.eval_seconds)))
        cfg.time_scale = max(1.0, min(30.0, float(cfg.time_scale)))

        cfg.mutation_rate = max(0.001, min(1.0, float(cfg.mutation_rate)))
        cfg.mutation_sigma = max(0.001, min(3.0, float(cfg.mutation_sigma)))
        cfg.elites = max(1, min(24, int(round(cfg.elites))))

        if cfg.elites >= cfg.population:
            cfg.elites = max(1, cfg.population - 1)

        for name in [
            "fall_event_penalty",
            "fall_frame_penalty",
            "fall_depth_penalty",
            "reset_frame_penalty",
            "stall_frame_penalty",
            "hard_fail_penalty",
        ]:
            value = float(getattr(cfg, name))
            setattr(cfg, name, max(0.0, min(2_000_000.0, value)))

        return cfg


@dataclass
class CandidateMetrics:
    fitness: float
    max_checkpoint: int
    track_progress_pct: float
    first_checkpoint_progress_pct: float
    distance_to_first_checkpoint: float
    checkpoints_cleared: int
    next_checkpoint_index: int
    checkpoint_leg_progress_pct: float
    distance_to_next_checkpoint_pct: float
    finish_frame: int | None
    avg_speed: float
    max_speed: float
    progress_reward: float
    speed_reward: float
    checkpoint_reward: float
    finish_reward: float
    stability_reward: float
    penalty_total: float
    collision_cost: float
    airborne_frames: int
    off_track_frames: int
    fall_events: int
    min_y: float
    reset_frames: int
    stall_frames: int
    hard_fail: bool


@dataclass
class GlobalBest:
    genome: list[float]
    metrics: CandidateMetrics


@dataclass
class TrainerSnapshot:
    version: int
    track: str
    config: dict[str, float | int | bool]
    generation_completed: int
    eval_count: int
    population: list[list[float]]
    global_best: dict[str, object] | None
    saved_at: str


@dataclass
class TrainerUpdate:
    kind: str
    generation: int
    generations: int
    endless_mode: bool
    candidate: int
    population: int
    eval_count: int
    evals_per_min: float
    eta_seconds: float | None
    remaining_evals: int | None
    best: GlobalBest | None
    latest_metrics: CandidateMetrics | None
    snapshot: TrainerSnapshot | None = None
    message: str = ""


class PythonGATrainer(threading.Thread):
    FEATURE_COUNT = 12
    OUTPUT_COUNT = 5
    STRIDE = FEATURE_COUNT + 1  # weights + bias per output
    GENE_CLAMP = 3.0
    GENOME_SIZE = OUTPUT_COUNT * STRIDE  # 65

    def __init__(
        self,
        *,
        track: str,
        config: GAConfig,
        resume_snapshot: TrainerSnapshot | None,
        update_queue: queue.Queue[TrainerUpdate],
        log_queue: queue.Queue[str],
        stop_event: threading.Event,
        live_evaluator: Callable[[list[float], GAConfig, threading.Event], CandidateMetrics | None] | None = None,
        live_evaluator_pool: list[
            Callable[[list[float], GAConfig, threading.Event], CandidateMetrics | None]
        ]
        | None = None,
    ) -> None:
        super().__init__(daemon=True)
        self.track = track
        self.config = config.normalized()
        self.resume_snapshot = resume_snapshot
        self.update_queue = update_queue
        self.log_queue = log_queue
        self.stop_event = stop_event
        self.live_evaluator = live_evaluator
        self.live_evaluator_pool = [fn for fn in (live_evaluator_pool or []) if callable(fn)]
        if self.live_evaluator is not None and not self.live_evaluator_pool:
            self.live_evaluator_pool = [self.live_evaluator]
        if self.live_evaluator is None and self.live_evaluator_pool:
            self.live_evaluator = self.live_evaluator_pool[0]
        self._live_eval_failures = 0
        self._live_eval_failures_lock = threading.Lock()

        # Deterministic hidden objective per track; this makes training behavior stable.
        seed_bytes = hashlib.sha256(self.track.encode("utf-8")).digest()
        self.objective_seed = int.from_bytes(seed_bytes[:8], "big")
        self.rng = random.Random(self.objective_seed ^ int(time.time() * 1_000_000))

    def run(self) -> None:
        try:
            self._run_training()
        except Exception as err:  # pragma: no cover - safety guard
            tb = traceback.format_exc()
            self.log_queue.put(f"Trainer error: {err}")
            self.log_queue.put(tb.rstrip())
            self.update_queue.put(
                TrainerUpdate(
                    kind="error",
                    generation=0,
                    generations=self.config.generations,
                    endless_mode=self.config.endless_mode,
                    candidate=0,
                    population=self.config.population,
                    eval_count=0,
                    evals_per_min=0.0,
                    eta_seconds=None,
                    remaining_evals=None,
                    best=None,
                    latest_metrics=None,
                    message=f"{err} (see log for traceback)",
                )
            )

    @staticmethod
    def _estimate_eta_seconds(*, total_evals: int | None, eval_count: int, evals_per_min: float) -> float | None:
        if total_evals is None:
            return None
        remaining = max(0, total_evals - eval_count)
        if remaining <= 0:
            return 0.0
        if evals_per_min <= 0.001:
            return None
        return (remaining / evals_per_min) * 60.0

    def _record_live_failure(self) -> int:
        with self._live_eval_failures_lock:
            self._live_eval_failures += 1
            return self._live_eval_failures

    def _reset_live_failures(self) -> None:
        with self._live_eval_failures_lock:
            self._live_eval_failures = 0

    @staticmethod
    def _hard_fail_metrics(cfg: GAConfig) -> CandidateMetrics:
        penalty_total = max(
            50_000.0,
            float(cfg.hard_fail_penalty)
            + float(cfg.fall_event_penalty)
            + float(cfg.fall_frame_penalty) * 120.0
            + float(cfg.stall_frame_penalty) * 240.0
            + float(cfg.reset_frame_penalty) * 20.0,
        )
        return CandidateMetrics(
            fitness=-float(penalty_total),
            max_checkpoint=0,
            track_progress_pct=0.0,
            first_checkpoint_progress_pct=0.0,
            distance_to_first_checkpoint=1.0,
            checkpoints_cleared=0,
            next_checkpoint_index=1,
            checkpoint_leg_progress_pct=0.0,
            distance_to_next_checkpoint_pct=100.0,
            finish_frame=None,
            avg_speed=0.0,
            max_speed=0.0,
            progress_reward=0.0,
            speed_reward=0.0,
            checkpoint_reward=0.0,
            finish_reward=0.0,
            stability_reward=0.0,
            penalty_total=float(penalty_total),
            collision_cost=0.0,
            airborne_frames=0,
            off_track_frames=240,
            fall_events=1,
            min_y=-9.0,
            reset_frames=1,
            stall_frames=240,
            hard_fail=True,
        )

    def _evaluate_live_candidate(
        self,
        *,
        evaluator: Callable[[list[float], GAConfig, threading.Event], CandidateMetrics | None] | None,
        genome: list[float],
        cfg: GAConfig,
        candidate_idx: int,
    ) -> CandidateMetrics:
        if evaluator is None:
            self.log_queue.put(
                "Real mode was requested but no live evaluator is attached. Applying hard-fail penalty."
            )
            return self._hard_fail_metrics(cfg)

        metrics: CandidateMetrics | None = None
        try:
            metrics = evaluator(list(genome), cfg, self.stop_event)
        except Exception as err:
            self.log_queue.put(
                f"Live evaluator crashed for candidate {candidate_idx}: {err}. Applying hard-fail penalty."
            )
            metrics = None

        if metrics is None:
            live_eval_failures = self._record_live_failure()
            if live_eval_failures <= 3 or (live_eval_failures % 10) == 0:
                self.log_queue.put(
                    f"Live evaluator returned no result for candidate {candidate_idx}. "
                    "Applying hard-fail penalty and continuing."
                )
            return self._hard_fail_metrics(cfg)

        self._reset_live_failures()
        return metrics

    def _run_training(self) -> None:
        cfg = self.config

        waypoints = self._generate_waypoints(self.track)
        population: list[list[float]]
        generation_start = 1
        eval_count = 0
        global_best: GlobalBest | None = None
        best_fitness_seen = -1e30
        stagnation_generations = 0

        if self.resume_snapshot is not None:
            snap = self.resume_snapshot
            loaded_pop = [self._sanitize_genome(genome) for genome in snap.population]
            loaded_pop = [g for g in loaded_pop if g is not None]
            population = loaded_pop[: cfg.population]
            while len(population) < cfg.population:
                population.append(self._random_genome())

            if cfg.endless_mode:
                generation_start = max(1, snap.generation_completed + 1)
            else:
                generation_start = min(cfg.generations + 1, max(1, snap.generation_completed + 1))
            eval_count = max(0, int(snap.eval_count))
            global_best = self._global_best_from_snapshot(snap.global_best)
            if global_best is not None:
                best_fitness_seen = global_best.metrics.fitness
            self.log_queue.put(
                "Resuming snapshot: generation_completed="
                f"{snap.generation_completed}, eval_count={eval_count}, population={len(population)}"
            )
        else:
            population = [self._random_genome() for _ in range(cfg.population)]

        if global_best is None:
            self.log_queue.put(
                "Starting new Python GA run: "
                f"population={cfg.population}, generations={cfg.generations}, endless_mode={cfg.endless_mode}, "
                f"eval_seconds={cfg.eval_seconds:.2f}, time_scale={cfg.time_scale:.2f}, "
                f"mode={'real' if cfg.real_mode else 'synthetic'}"
            )
        else:
            self.log_queue.put(
                "Starting resumed Python GA run: "
                f"generation_start={generation_start}, generations={cfg.generations}, endless_mode={cfg.endless_mode}, "
                f"time_scale={cfg.time_scale:.2f}, mode={'real' if cfg.real_mode else 'synthetic'}"
            )

        started_at = time.time()
        planned_total_evals = None if cfg.endless_mode else (cfg.population * cfg.generations)

        if not cfg.endless_mode and generation_start > cfg.generations:
            snapshot = self._make_snapshot(
                generation_completed=cfg.generations,
                eval_count=eval_count,
                population=population,
                global_best=global_best,
            )
            self.update_queue.put(
                TrainerUpdate(
                    kind="finished",
                    generation=cfg.generations,
                    generations=cfg.generations,
                    endless_mode=False,
                    candidate=0,
                    population=cfg.population,
                    eval_count=eval_count,
                    evals_per_min=0.0,
                    eta_seconds=0.0,
                    remaining_evals=0,
                    best=global_best,
                    latest_metrics=None,
                    snapshot=snapshot,
                    message="Snapshot already complete for requested generations.",
                )
            )
            return

        generation = generation_start
        last_completed_generation = max(0, generation_start - 1)
        last_candidate_emit_ts = 0.0
        last_candidate_snapshot_eval = eval_count
        if cfg.real_mode and len(self.live_evaluator_pool) > 1:
            self.log_queue.put(
                f"Real telemetry parallel evaluation enabled: workers={len(self.live_evaluator_pool)}"
            )
        while True:
            if self.stop_event.is_set():
                break
            if not cfg.endless_mode and generation > cfg.generations:
                break

            results: list[tuple[list[float], CandidateMetrics]] = []
            generation_candidate_count = 0

            def _record_candidate(genome: list[float], metrics: CandidateMetrics) -> None:
                nonlocal eval_count, global_best, generation_candidate_count
                nonlocal last_candidate_emit_ts, last_candidate_snapshot_eval
                generation_candidate_count += 1
                results.append((genome, metrics))

                eval_count += 1
                elapsed = max(0.001, time.time() - started_at)
                evals_per_min = (eval_count / elapsed) * 60.0
                remaining_evals = None if planned_total_evals is None else max(0, planned_total_evals - eval_count)
                eta_seconds = self._estimate_eta_seconds(
                    total_evals=planned_total_evals,
                    eval_count=eval_count,
                    evals_per_min=evals_per_min,
                )

                new_global_best = False
                if global_best is None or metrics.fitness > global_best.metrics.fitness:
                    new_global_best = True
                    global_best = GlobalBest(genome=list(genome), metrics=metrics)
                    self.log_queue.put(
                        "New best fitness="
                        f"{metrics.fitness:.2f} checkpoint={metrics.max_checkpoint} "
                        f"falls={metrics.fall_events} min_y={metrics.min_y:.2f}"
                    )

                now_ts = time.time()
                should_emit_candidate = (
                    generation_candidate_count <= 2
                    or generation_candidate_count == cfg.population
                    or new_global_best
                    or (now_ts - last_candidate_emit_ts) >= 0.40
                )
                if not should_emit_candidate:
                    return

                snapshot: TrainerSnapshot | None = None
                snapshot_interval_evals = max(12, cfg.population // 2)
                if (
                    new_global_best
                    or generation_candidate_count == cfg.population
                    or (eval_count - last_candidate_snapshot_eval) >= snapshot_interval_evals
                ):
                    snapshot = self._make_snapshot(
                        generation_completed=max(0, generation - 1),
                        eval_count=eval_count,
                        population=population,
                        global_best=global_best,
                    )
                    last_candidate_snapshot_eval = eval_count

                self.update_queue.put(
                    TrainerUpdate(
                        kind="candidate",
                        generation=generation,
                        generations=cfg.generations,
                        endless_mode=cfg.endless_mode,
                        candidate=generation_candidate_count,
                        population=cfg.population,
                        eval_count=eval_count,
                        evals_per_min=evals_per_min,
                        eta_seconds=eta_seconds,
                        remaining_evals=remaining_evals,
                        best=global_best,
                        latest_metrics=metrics,
                        snapshot=snapshot,
                    )
                )
                last_candidate_emit_ts = now_ts

            if cfg.real_mode:
                evaluator_pool = [fn for fn in self.live_evaluator_pool if callable(fn)]
                if not evaluator_pool:
                    self.log_queue.put(
                        "Real mode was requested but no live evaluator is attached. Training cannot continue."
                    )
                    self.stop_event.set()
                    break

                if len(evaluator_pool) <= 1:
                    evaluator = evaluator_pool[0]
                    for candidate_idx, genome in enumerate(population, start=1):
                        if self.stop_event.is_set():
                            break
                        metrics = self._evaluate_live_candidate(
                            evaluator=evaluator,
                            genome=list(genome),
                            cfg=cfg,
                            candidate_idx=candidate_idx,
                        )
                        _record_candidate(genome, metrics)

                        # Speed control: increase time_scale -> less wall-clock evaluation delay.
                        sleep_s = max(0.0, (cfg.eval_seconds / cfg.time_scale) * 0.004)
                        if sleep_s > 0:
                            time.sleep(min(0.10, sleep_s))
                else:
                    max_workers = max(1, min(len(evaluator_pool), len(population)))
                    assignments: list[list[tuple[int, list[float]]]] = [[] for _ in range(max_workers)]
                    for candidate_idx, genome in enumerate(population, start=1):
                        worker_idx = (candidate_idx - 1) % max_workers
                        assignments[worker_idx].append((candidate_idx, list(genome)))

                    completion_q: queue.Queue[tuple[int, list[float], CandidateMetrics]] = queue.Queue()

                    def _worker(
                        evaluator: Callable[[list[float], GAConfig, threading.Event], CandidateMetrics | None],
                        jobs: list[tuple[int, list[float]]],
                    ) -> None:
                        for candidate_idx, genome in jobs:
                            if self.stop_event.is_set():
                                break
                            metrics = self._evaluate_live_candidate(
                                evaluator=evaluator,
                                genome=list(genome),
                                cfg=cfg,
                                candidate_idx=candidate_idx,
                            )
                            completion_q.put((candidate_idx, genome, metrics))

                    executor = ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="pyga-live")
                    try:
                        futures = []
                        for worker_idx in range(max_workers):
                            jobs = assignments[worker_idx]
                            if not jobs:
                                continue
                            evaluator = evaluator_pool[worker_idx]
                            futures.append(executor.submit(_worker, evaluator, jobs))

                        pending = set(futures)
                        while pending:
                            try:
                                _candidate_idx, genome, metrics = completion_q.get(timeout=0.25)
                                _record_candidate(genome, metrics)
                            except queue.Empty:
                                pass
                            done, pending = wait(pending, timeout=0.0, return_when=FIRST_COMPLETED)
                            if done:
                                for future in done:
                                    try:
                                        future.result()
                                    except Exception as err:
                                        self.log_queue.put(
                                            f"Live evaluator worker failed: {err}. Continuing with partial results."
                                        )

                        while True:
                            try:
                                _candidate_idx, genome, metrics = completion_q.get_nowait()
                            except queue.Empty:
                                break
                            _record_candidate(genome, metrics)
                    finally:
                        executor.shutdown(wait=True, cancel_futures=True)
            else:
                for genome in population:
                    if self.stop_event.is_set():
                        break
                    metrics = self._evaluate(genome, waypoints)
                    _record_candidate(genome, metrics)

                    # Speed control: increase time_scale -> less wall-clock evaluation delay.
                    sleep_s = max(0.0, (cfg.eval_seconds / cfg.time_scale) * 0.004)
                    if sleep_s > 0:
                        time.sleep(min(0.10, sleep_s))

            if not results or self.stop_event.is_set():
                break

            results.sort(key=lambda item: item[1].fitness, reverse=True)
            best_gen = results[0][1]
            generation_label = "∞" if cfg.endless_mode else str(cfg.generations)
            self.log_queue.put(
                f"Generation {generation}/{generation_label} best={best_gen.fitness:.2f} "
                f"checkpoint={best_gen.max_checkpoint} falls={best_gen.fall_events}"
            )

            if best_gen.fitness > best_fitness_seen + 1e-6:
                best_fitness_seen = best_gen.fitness
                stagnation_generations = 0
            else:
                stagnation_generations += 1

            mutation_boost = 1.0 + min(3.0, stagnation_generations * 0.22)
            adaptive_mutation_rate = min(0.78, cfg.mutation_rate * (1.0 + stagnation_generations * 0.10))
            adaptive_mutation_sigma = min(3.0, cfg.mutation_sigma * mutation_boost)
            diversity_inject_ratio = 0.0
            if stagnation_generations >= 6:
                diversity_inject_ratio = min(0.55, 0.08 + (stagnation_generations - 6) * 0.04)

            elite_keep = cfg.elites
            if stagnation_generations >= 12 and cfg.elites > 1:
                elite_keep = max(1, cfg.elites // 2)

            tournament_k = 3
            if stagnation_generations >= 10:
                tournament_k = 2

            immigrant_ratio = 0.04
            if stagnation_generations >= 8:
                immigrant_ratio = min(0.30, 0.10 + (stagnation_generations - 8) * 0.03)
            immigrant_count = int(round(cfg.population * immigrant_ratio))

            if stagnation_generations >= 4 and (stagnation_generations == 4 or stagnation_generations % 2 == 0):
                self.log_queue.put(
                    "Stagnation mitigation active: "
                    f"gens_without_best={stagnation_generations}, "
                    f"mutation_rate={adaptive_mutation_rate:.3f}, "
                    f"mutation_sigma={adaptive_mutation_sigma:.3f}, "
                    f"elite_keep={elite_keep}, "
                    f"tournament_k={tournament_k}, "
                    f"immigrants={immigrant_count}, "
                    f"diversity_injection={diversity_inject_ratio:.2f}"
                )

            next_population: list[list[float]] = []

            for elite_idx in range(min(elite_keep, len(results))):
                next_population.append(list(results[elite_idx][0]))

            immigrant_count = max(1, immigrant_count)
            immigrant_slots = min(max(0, cfg.population - len(next_population)), immigrant_count)
            for _ in range(immigrant_slots):
                next_population.append(self._random_genome())

            while len(next_population) < cfg.population:
                if diversity_inject_ratio > 0.0 and self.rng.random() < diversity_inject_ratio:
                    next_population.append(self._random_genome())
                    continue
                parent_a, idx_a = self._tournament_select(results, k=tournament_k)
                parent_b, _ = self._tournament_select(results, k=tournament_k, exclude_index=idx_a)
                child = self._crossover(parent_a, parent_b)
                self._mutate(child, adaptive_mutation_rate, adaptive_mutation_sigma)
                next_population.append(child)

            population = next_population

            elapsed = max(0.001, time.time() - started_at)
            evals_per_min = (eval_count / elapsed) * 60.0
            remaining_evals = None if planned_total_evals is None else max(0, planned_total_evals - eval_count)
            eta_seconds = self._estimate_eta_seconds(
                total_evals=planned_total_evals,
                eval_count=eval_count,
                evals_per_min=evals_per_min,
            )
            snapshot = self._make_snapshot(
                generation_completed=generation,
                eval_count=eval_count,
                population=population,
                global_best=global_best,
            )
            self.update_queue.put(
                TrainerUpdate(
                    kind="generation",
                    generation=generation,
                    generations=cfg.generations,
                    endless_mode=cfg.endless_mode,
                    candidate=cfg.population,
                    population=cfg.population,
                    eval_count=eval_count,
                    evals_per_min=evals_per_min,
                    eta_seconds=eta_seconds,
                    remaining_evals=remaining_evals,
                    best=global_best,
                    latest_metrics=best_gen,
                    snapshot=snapshot,
                )
            )
            last_completed_generation = generation
            generation += 1

        if cfg.endless_mode:
            final_generation = max(0, last_completed_generation)
        else:
            if self.stop_event.is_set():
                final_generation = max(0, last_completed_generation)
            else:
                final_generation = cfg.generations

        elapsed = max(0.001, time.time() - started_at)
        final_evals_per_min = (eval_count / elapsed) * 60.0

        final_snapshot = self._make_snapshot(
            generation_completed=final_generation,
            eval_count=eval_count,
            population=population,
            global_best=global_best,
        )

        self.update_queue.put(
            TrainerUpdate(
                kind="finished",
                generation=final_generation,
                generations=cfg.generations,
                endless_mode=cfg.endless_mode,
                candidate=0,
                population=cfg.population,
                eval_count=eval_count,
                evals_per_min=final_evals_per_min,
                eta_seconds=0.0 if (not cfg.endless_mode and not self.stop_event.is_set()) else None,
                remaining_evals=(
                    0
                    if (not cfg.endless_mode and not self.stop_event.is_set())
                    else (None if planned_total_evals is None else max(0, planned_total_evals - eval_count))
                ),
                best=global_best,
                latest_metrics=None,
                snapshot=final_snapshot,
                message=(
                    "Training stopped."
                    if self.stop_event.is_set()
                    else ("Training complete." if not cfg.endless_mode else "Endless training active.")
                ),
            )
        )

    def _generate_waypoints(self, track: str) -> list[tuple[float, float]]:
        seed = int.from_bytes(hashlib.sha256(track.encode("utf-8")).digest()[:8], "big")
        rng = random.Random(seed)
        waypoints: list[tuple[float, float]] = []
        x, z = 0.0, 0.0
        heading = 0.0
        for _ in range(120):
            step_len = rng.uniform(6.0, 14.0)
            heading += rng.gauss(0.0, 0.18)
            x += math.cos(heading) * step_len
            z += math.sin(heading) * step_len
            waypoints.append((x, z))
        return waypoints

    def _random_genome(self) -> list[float]:
        return [self.rng.uniform(-1.0, 1.0) for _ in range(self.GENOME_SIZE)]

    def _sanitize_genome(self, genome: object) -> list[float] | None:
        if not isinstance(genome, list):
            return None
        if len(genome) < self.GENOME_SIZE:
            return None
        if len(genome) > self.GENOME_SIZE:
            genome = genome[: self.GENOME_SIZE]
        out: list[float] = []
        for value in genome:
            try:
                v = float(value)
            except Exception:
                return None
            if not math.isfinite(v):
                return None
            out.append(max(-self.GENE_CLAMP, min(self.GENE_CLAMP, v)))
        return out

    def _tournament_select(
        self,
        ranked: list[tuple[list[float], CandidateMetrics]],
        *,
        k: int,
        exclude_index: int | None = None,
    ) -> tuple[list[float], int]:
        best_item: tuple[list[float], CandidateMetrics] | None = None
        best_index: int = -1
        pool_size = len(ranked)
        for _ in range(max(1, k)):
            idx = self.rng.randrange(0, pool_size)
            if exclude_index is not None and pool_size > 1:
                while idx == exclude_index:
                    idx = self.rng.randrange(0, pool_size)
            candidate = ranked[idx]
            if best_item is None or candidate[1].fitness > best_item[1].fitness:
                best_item = candidate
                best_index = idx
        assert best_item is not None
        return list(best_item[0]), best_index

    def _crossover(self, a: list[float], b: list[float]) -> list[float]:
        return [a[i] if self.rng.random() < 0.5 else b[i] for i in range(self.GENOME_SIZE)]

    def _mutate(self, genome: list[float], mutation_rate: float, mutation_sigma: float) -> None:
        for idx in range(len(genome)):
            if self.rng.random() < mutation_rate:
                genome[idx] += self.rng.gauss(0.0, mutation_sigma)
                genome[idx] = max(-self.GENE_CLAMP, min(self.GENE_CLAMP, genome[idx]))

    @staticmethod
    def _policy_controls(
        genome: list[float],
        features: list[float],
    ) -> dict[str, bool]:
        fc = PythonGATrainer.FEATURE_COUNT
        oc = PythonGATrainer.OUTPUT_COUNT
        stride = fc + 1
        outputs = [0.0] * oc
        for o in range(oc):
            base = o * stride
            s = genome[base + fc]
            for f in range(fc):
                s += genome[base + f] * features[f]
            outputs[o] = s
        right_score = outputs[1]
        left_score = outputs[3]
        return {
            "up": outputs[0] > 0.0,
            "right": right_score > 0.2 and right_score > left_score + 0.02,
            "down": outputs[2] > 0.65,
            "left": left_score > 0.2 and left_score > right_score + 0.02,
            "reset": outputs[4] > 1.6,
        }

    def _evaluate(self, genome: list[float], waypoints: list[tuple[float, float]]) -> CandidateMetrics:
        cfg = self.config

        # Simple 2D kinematic simulation using the genome as a neural-network policy.
        num_steps = 300
        dt = 0.10
        accel = 4.5
        brake = 3.0
        turn_rate = 0.07
        friction = 0.985
        max_sim_speed = 320.0

        x, z = 0.0, 0.0
        yaw = 0.0
        speed = 0.0
        max_speed = 0.0
        speed_sum = 0.0
        checkpoint = 0
        collision_cost = 0.0
        airborne_frames = 0
        off_track_frames = 0
        fall_events = 0
        reset_frames = 0
        stall_frames = 0
        distance_travelled = 0.0
        max_dist_from_start = 0.0
        was_off_track = False
        started = False
        finished_frame: int | None = None
        min_y = 0.0
        prev_checkpoint = 0

        fall_y = -5.2
        hard_fail_y = -12.0
        hard_fail = False
        contact_count = 4.0  # Constant: simplified sim assumes all wheels grounded

        for step in range(num_steps):
            planar_speed = speed / max_sim_speed * 3.0
            features = [
                max(-2.0, min(2.0, speed / max_sim_speed)),
                max(-2.0, min(2.0, planar_speed / 3.0)),
                max(-2.0, min(2.0, checkpoint / 60.0)),
                math.sin(yaw),
                math.cos(yaw),
                max(-2.0, min(2.0, contact_count / 4.0)),
                0.0,
                0.5,
                0.0,
                max(-2.0, min(2.0, collision_cost / 40.0)),
                1.0 if off_track_frames > 0 and was_off_track else 0.0,
                1.0 if started else 0.0,
            ]

            controls = self._policy_controls(genome, features)

            if controls["up"]:
                speed = min(max_sim_speed, speed + accel)
                started = True
            if controls["down"]:
                speed = max(0.0, speed - brake)
            if controls["left"]:
                yaw -= turn_rate
            if controls["right"]:
                yaw += turn_rate
            if controls["reset"]:
                reset_frames += 1
                speed = 0.0

            speed *= friction
            dx = math.cos(yaw) * speed * dt
            dz = math.sin(yaw) * speed * dt
            seg = math.sqrt(dx * dx + dz * dz)
            x += dx
            z += dz
            distance_travelled += seg

            dist_from_start = math.sqrt(x * x + z * z)
            if dist_from_start > max_dist_from_start:
                max_dist_from_start = dist_from_start

            speed_sum += speed
            if speed > max_speed:
                max_speed = speed

            # Check checkpoints
            if checkpoint < len(waypoints):
                wp = waypoints[checkpoint]
                dist_to_wp = math.sqrt((x - wp[0]) ** 2 + (z - wp[1]) ** 2)
                if dist_to_wp < 10.0:
                    checkpoint += 1
                    stall_frames = 0

            if checkpoint == prev_checkpoint and speed < 12.0:
                stall_frames += 1
            prev_checkpoint = checkpoint

            # Simulate off-track: car deviating far from the next waypoint line
            if checkpoint < len(waypoints):
                wp = waypoints[checkpoint]
                lateral_dist = math.sqrt((x - wp[0]) ** 2 + (z - wp[1]) ** 2)
                sim_y = 0.0 - max(0.0, (lateral_dist - 30.0)) * 0.35
            else:
                sim_y = 0.0
            if sim_y < min_y:
                min_y = sim_y
            if sim_y < fall_y:
                off_track_frames += 1
                if not was_off_track:
                    fall_events += 1
                was_off_track = True
            else:
                was_off_track = False
            if sim_y < hard_fail_y:
                hard_fail = True

            # Finish detection (only if not in abort state)
            if checkpoint >= 118 and finished_frame is None and not hard_fail and off_track_frames <= 520:
                finished_frame = step

            if hard_fail or off_track_frames > 520:
                break

        actual_steps = min(step + 1, num_steps) if num_steps > 0 else 1
        avg_speed = speed_sum / max(1, actual_steps)

        # Derive checkpoint-based progress metrics.
        checkpoint_span = 12
        total_checkpoints = 10
        track_progress_pct = max(0.0, min(100.0, (checkpoint / 120.0) * 100.0))
        first_checkpoint_progress_pct = max(0.0, min(100.0, (checkpoint / 12.0) * 100.0))
        distance_to_first_checkpoint = max(0.0, (12.0 - checkpoint) / 12.0)
        checkpoints_cleared = int(max(0, min(total_checkpoints, checkpoint // checkpoint_span)))
        if checkpoints_cleared >= total_checkpoints:
            next_checkpoint_index = total_checkpoints
            checkpoint_leg_progress_pct = 100.0
            distance_to_next_checkpoint_pct = 0.0
        else:
            next_checkpoint_index = checkpoints_cleared + 1
            leg_start = checkpoints_cleared * checkpoint_span
            leg_end = next_checkpoint_index * checkpoint_span
            leg_ratio = (checkpoint - leg_start) / max(1.0, float(leg_end - leg_start))
            checkpoint_leg_progress_pct = max(0.0, min(100.0, leg_ratio * 100.0))
            distance_to_next_checkpoint_pct = max(0.0, 100.0 - checkpoint_leg_progress_pct)

        progress_reward = checkpoint * 17000.0 + math.pow(max(0, checkpoint), 1.65) * 260.0
        if checkpoint >= 55:
            progress_reward += (checkpoint - 55) * 3200.0
        progress_reward += distance_travelled * 120.0 + max_dist_from_start * 220.0
        speed_reward = avg_speed * 110.0 + max_speed * 24.0
        # checkpoint_reward and stability_reward are not part of the JS
        # fitnessFromMetrics function; kept as zero so reported metrics stay
        # consistent but do not affect the fitness score.
        checkpoint_reward = 0.0
        stability_reward = 0.0
        finish_reward = 0.0
        if finished_frame is not None:
            finish_reward += 350000.0
            finish_reward -= finished_frame * 70.0

        penalty_total = 0.0
        penalty_total += collision_cost * 7.5
        penalty_total += airborne_frames * 1.2
        penalty_total += max(0, off_track_frames - 24) * cfg.fall_frame_penalty
        penalty_total += fall_events * cfg.fall_event_penalty
        penalty_total += reset_frames * cfg.reset_frame_penalty
        penalty_total += stall_frames * cfg.stall_frame_penalty
        if min_y < fall_y:
            penalty_total += (fall_y - min_y) * cfg.fall_depth_penalty
        if hard_fail:
            penalty_total += cfg.hard_fail_penalty

        # Fitness uses the same formula as fitnessFromMetrics in the JS bridge.
        fitness = (
            progress_reward + speed_reward + stability_reward + finish_reward
            - penalty_total
        )
        if started:
            fitness += 800.0

        return CandidateMetrics(
            fitness=fitness,
            max_checkpoint=checkpoint,
            track_progress_pct=track_progress_pct,
            first_checkpoint_progress_pct=first_checkpoint_progress_pct,
            distance_to_first_checkpoint=distance_to_first_checkpoint,
            checkpoints_cleared=checkpoints_cleared,
            next_checkpoint_index=next_checkpoint_index,
            checkpoint_leg_progress_pct=checkpoint_leg_progress_pct,
            distance_to_next_checkpoint_pct=distance_to_next_checkpoint_pct,
            finish_frame=finished_frame,
            avg_speed=avg_speed,
            max_speed=max_speed,
            progress_reward=progress_reward,
            speed_reward=speed_reward,
            checkpoint_reward=checkpoint_reward,
            finish_reward=finish_reward,
            stability_reward=stability_reward,
            penalty_total=penalty_total,
            collision_cost=collision_cost,
            airborne_frames=airborne_frames,
            off_track_frames=off_track_frames,
            fall_events=fall_events,
            min_y=min_y,
            reset_frames=reset_frames,
            stall_frames=stall_frames,
            hard_fail=hard_fail,
        )

    def _global_best_from_snapshot(self, raw: dict[str, object] | None) -> GlobalBest | None:
        if not isinstance(raw, dict):
            return None

        genome = self._sanitize_genome(raw.get("genome"))
        if genome is None:
            return None

        def n_float(key: str, default: float) -> float:
            try:
                value = float(raw.get(key, default))
            except Exception:
                return default
            if not math.isfinite(value):
                return default
            return value

        def n_int(key: str, default: int) -> int:
            try:
                return int(raw.get(key, default))
            except Exception:
                return default

        finish_value = raw.get("finish_frame")
        finish_frame = None if finish_value is None else n_int("finish_frame", 0)
        max_checkpoint = max(0, n_int("max_checkpoint", 0))
        derived_cleared = max(0, min(10, max_checkpoint // 12))
        if derived_cleared >= 10:
            derived_next_idx = 10
            derived_leg_progress = 100.0
            derived_next_dist = 0.0
        else:
            derived_next_idx = derived_cleared + 1
            leg_start = derived_cleared * 12
            leg_end = derived_next_idx * 12
            derived_leg_progress = max(0.0, min(100.0, ((max_checkpoint - leg_start) / max(1.0, leg_end - leg_start)) * 100.0))
            derived_next_dist = max(0.0, 100.0 - derived_leg_progress)

        metrics = CandidateMetrics(
            fitness=n_float("fitness", -1e15),
            max_checkpoint=max_checkpoint,
            track_progress_pct=max(0.0, min(100.0, n_float("track_progress_pct", 0.0))),
            first_checkpoint_progress_pct=max(0.0, min(100.0, n_float("first_checkpoint_progress_pct", 0.0))),
            distance_to_first_checkpoint=max(0.0, n_float("distance_to_first_checkpoint", 0.0)),
            checkpoints_cleared=max(0, n_int("checkpoints_cleared", derived_cleared)),
            next_checkpoint_index=max(1, n_int("next_checkpoint_index", derived_next_idx)),
            checkpoint_leg_progress_pct=max(0.0, min(100.0, n_float("checkpoint_leg_progress_pct", derived_leg_progress))),
            distance_to_next_checkpoint_pct=max(0.0, min(100.0, n_float("distance_to_next_checkpoint_pct", derived_next_dist))),
            finish_frame=finish_frame,
            avg_speed=max(0.0, n_float("avg_speed", 0.0)),
            max_speed=max(0.0, n_float("max_speed", 0.0)),
            progress_reward=n_float("progress_reward", 0.0),
            speed_reward=n_float("speed_reward", 0.0),
            checkpoint_reward=n_float("checkpoint_reward", 0.0),
            finish_reward=n_float("finish_reward", 0.0),
            stability_reward=n_float("stability_reward", 0.0),
            penalty_total=max(0.0, n_float("penalty_total", 0.0)),
            collision_cost=max(0.0, n_float("collision_cost", 0.0)),
            airborne_frames=max(0, n_int("airborne_frames", 0)),
            off_track_frames=max(0, n_int("off_track_frames", 0)),
            fall_events=max(0, n_int("fall_events", 0)),
            min_y=n_float("min_y", 0.0),
            reset_frames=max(0, n_int("reset_frames", 0)),
            stall_frames=max(0, n_int("stall_frames", 0)),
            hard_fail=bool(raw.get("hard_fail", False)),
        )
        return GlobalBest(genome=genome, metrics=metrics)

    def _best_to_snapshot(self, best: GlobalBest | None) -> dict[str, object] | None:
        if best is None:
            return None
        m = best.metrics
        return {
            "genome": [round(x, 6) for x in best.genome],
            "fitness": round(m.fitness, 4),
            "max_checkpoint": m.max_checkpoint,
            "track_progress_pct": round(m.track_progress_pct, 4),
            "first_checkpoint_progress_pct": round(m.first_checkpoint_progress_pct, 4),
            "distance_to_first_checkpoint": round(m.distance_to_first_checkpoint, 6),
            "checkpoints_cleared": m.checkpoints_cleared,
            "next_checkpoint_index": m.next_checkpoint_index,
            "checkpoint_leg_progress_pct": round(m.checkpoint_leg_progress_pct, 4),
            "distance_to_next_checkpoint_pct": round(m.distance_to_next_checkpoint_pct, 4),
            "finish_frame": m.finish_frame,
            "avg_speed": round(m.avg_speed, 4),
            "max_speed": round(m.max_speed, 4),
            "progress_reward": round(m.progress_reward, 4),
            "speed_reward": round(m.speed_reward, 4),
            "checkpoint_reward": round(m.checkpoint_reward, 4),
            "finish_reward": round(m.finish_reward, 4),
            "stability_reward": round(m.stability_reward, 4),
            "penalty_total": round(m.penalty_total, 4),
            "collision_cost": round(m.collision_cost, 4),
            "airborne_frames": m.airborne_frames,
            "off_track_frames": m.off_track_frames,
            "fall_events": m.fall_events,
            "min_y": round(m.min_y, 4),
            "reset_frames": m.reset_frames,
            "stall_frames": m.stall_frames,
            "hard_fail": m.hard_fail,
        }

    def _make_snapshot(
        self,
        *,
        generation_completed: int,
        eval_count: int,
        population: list[list[float]],
        global_best: GlobalBest | None,
    ) -> TrainerSnapshot:
        return TrainerSnapshot(
            version=1,
            track=self.track,
            config=asdict(self.config),
            generation_completed=max(0, generation_completed),
            eval_count=max(0, eval_count),
            population=[[round(v, 6) for v in genome] for genome in population],
            global_best=self._best_to_snapshot(global_best),
            saved_at=datetime.datetime.now(datetime.timezone.utc).isoformat(),
        )


# =============================
# Snapshot persistence
# =============================


class ProgressStore:
    def __init__(self, root_dir: str) -> None:
        self.root_dir = root_dir
        self.base_dir = os.path.join(root_dir, "progress")
        self.autosave_base_dir = os.path.join(root_dir, "autosaves")
        os.makedirs(self.base_dir, exist_ok=True)
        os.makedirs(self.autosave_base_dir, exist_ok=True)

    @staticmethod
    def sanitize_track(track: str | None) -> str:
        raw = str(track or "summer1").strip().lower()
        safe = re.sub(r"[^a-z0-9_-]+", "", raw)
        return safe or "summer1"

    @staticmethod
    def sanitize_label(label: str | None) -> str:
        raw = str(label or "snapshot").strip().lower()
        safe = re.sub(r"[^a-z0-9_-]+", "_", raw).strip("_")
        if not safe:
            return "snapshot"
        return safe[:48]

    def ensure_track_dir(self, track: str | None) -> tuple[str, str]:
        safe_track = self.sanitize_track(track)
        track_dir = os.path.join(self.base_dir, safe_track)
        os.makedirs(track_dir, exist_ok=True)
        return safe_track, track_dir

    def ensure_autosave_track_dir(self, track: str | None) -> tuple[str, str]:
        safe_track = self.sanitize_track(track)
        track_dir = os.path.join(self.autosave_base_dir, safe_track)
        os.makedirs(track_dir, exist_ok=True)
        return safe_track, track_dir

    def list_snapshots(self, track: str | None) -> tuple[str, list[dict[str, object]]]:
        safe_track, track_dir = self.ensure_track_dir(track)
        rows: list[dict[str, object]] = []

        names = [name for name in os.listdir(track_dir) if name.endswith(".json")]
        names.sort(reverse=True)

        for name in names:
            path = os.path.join(track_dir, name)
            if not os.path.isfile(path):
                continue

            stat = os.stat(path)
            item: dict[str, object] = {
                "name": name,
                "bytes": stat.st_size,
                "modified_at": datetime.datetime.fromtimestamp(
                    stat.st_mtime,
                    tz=datetime.timezone.utc,
                ).isoformat(),
            }

            try:
                with open(path, "r", encoding="utf-8") as handle:
                    data = json.load(handle)
                if isinstance(data, dict):
                    if isinstance(data.get("label"), str):
                        item["label"] = data["label"]
                    if isinstance(data.get("saved_at"), str):
                        item["saved_at"] = data["saved_at"]
            except Exception:
                pass

            rows.append(item)

        return safe_track, rows

    def save(self, track: str | None, label: str | None, payload: dict[str, object]) -> dict[str, object]:
        safe_track, track_dir = self.ensure_track_dir(track)
        safe_label = self.sanitize_label(label)

        now = datetime.datetime.now(datetime.timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S")
        filename = f"{stamp}_{safe_label}.json"
        path = os.path.join(track_dir, filename)

        suffix = 1
        while os.path.exists(path):
            filename = f"{stamp}_{safe_label}_{suffix}.json"
            path = os.path.join(track_dir, filename)
            suffix += 1

        envelope = {
            "version": 1,
            "label": safe_label,
            "saved_at": now.isoformat(),
            "track": safe_track,
            **payload,
        }

        with open(path, "w", encoding="utf-8") as handle:
            json.dump(envelope, handle, indent=2, sort_keys=True)
            handle.write("\n")

        return {
            "track": safe_track,
            "name": filename,
            "path": path,
            "saved_at": envelope["saved_at"],
            "label": safe_label,
        }

    def save_autosave(
        self,
        track: str | None,
        payload: dict[str, object],
        *,
        max_count: int = 20,
    ) -> dict[str, object]:
        safe_track, track_dir = self.ensure_autosave_track_dir(track)

        now = datetime.datetime.now(datetime.timezone.utc)
        stamp = now.strftime("%Y%m%d_%H%M%S")
        filename = f"{stamp}_autosave.json"
        path = os.path.join(track_dir, filename)

        suffix = 1
        while os.path.exists(path):
            filename = f"{stamp}_autosave_{suffix}.json"
            path = os.path.join(track_dir, filename)
            suffix += 1

        envelope = {
            "version": 1,
            "label": "autosave",
            "saved_at": now.isoformat(),
            "track": safe_track,
            "autosave": True,
            **payload,
        }

        with open(path, "w", encoding="utf-8") as handle:
            json.dump(envelope, handle, indent=2, sort_keys=True)
            handle.write("\n")

        keep = max(1, int(max_count))
        names = sorted([name for name in os.listdir(track_dir) if name.endswith(".json")], reverse=True)
        for stale in names[keep:]:
            stale_path = os.path.join(track_dir, stale)
            try:
                os.remove(stale_path)
            except Exception:
                pass

        return {
            "track": safe_track,
            "name": filename,
            "path": path,
            "saved_at": envelope["saved_at"],
        }

    def load(self, track: str | None, name: str) -> tuple[str, dict[str, object]]:
        safe_track, track_dir = self.ensure_track_dir(track)
        base = os.path.basename(name)
        if base != name or not base.endswith(".json"):
            raise ValueError("invalid snapshot name")

        path = os.path.join(track_dir, base)
        if not os.path.isfile(path):
            raise FileNotFoundError(name)

        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)

        if not isinstance(data, dict):
            raise ValueError("snapshot file is not a JSON object")

        return safe_track, data


# =============================
# Tk GUI
# =============================


class ControlCenterGUI:
    HISTORY_MAX = 360
    SUMMER1_OVERLAY_SAMPLES = 161
    SUMMER1_OVERLAY_ANCHORS: list[tuple[float, float]] = [
        (0.07, 0.24),
        (0.18, 0.17),
        (0.36, 0.15),
        (0.56, 0.20),
        (0.75, 0.18),
        (0.89, 0.30),
        (0.90, 0.45),
        (0.82, 0.60),
        (0.70, 0.69),
        (0.66, 0.81),
        (0.54, 0.88),
        (0.38, 0.86),
        (0.24, 0.76),
        (0.16, 0.62),
        (0.11, 0.48),
        (0.08, 0.34),
        (0.07, 0.24),
    ]

    def __init__(self, project_dir: str) -> None:
        self.project_dir = project_dir
        self.log_dir = os.path.join(self.project_dir, "logs")
        os.makedirs(self.log_dir, exist_ok=True)
        self.log_file_path = os.path.join(self.log_dir, "control_center.log")
        self.error_log_path = os.path.join(self.log_dir, "error_events.ndjson")
        self.error_log_lock = threading.Lock()

        self.events: queue.Queue[TrainerUpdate] = queue.Queue()
        self.log_events: queue.Queue[str] = queue.Queue()

        self.server = StaticServer(project_dir)
        self.browser = BrowserRunManager(self._queue_log)
        self.progress = ProgressStore(project_dir)

        self.root = tk.Tk()
        self.root.title("PolyTrack Python Control Center")
        self.root.geometry("1280x940")
        self.root.minsize(1080, 820)

        self.trainer_stop_event = threading.Event()
        self.trainer_thread: PythonGATrainer | None = None
        self.latest_snapshot: TrainerSnapshot | None = None
        self.resume_snapshot: TrainerSnapshot | None = None

        self.history: dict[str, list[tuple[int, float]]] = {
            "fitness": [],
            "checkpoint": [],
            "finish_time": [],
            "evals": [],
            "avg_speed": [],
        }
        self.history_counter = 0

        self.last_metrics: CandidateMetrics | None = None
        self.global_best: GlobalBest | None = None

        self._build_state()
        self._build_ui()
        self._bind_events()

        self._refresh_snapshot_list()
        self._refresh_instance_progress_panel()
        self._tick_poll_events()
        self.root.after(5 * 60 * 1000, self._tick_autosave)

    def _build_state(self) -> None:
        self.track_var = tk.StringVar(value="summer1")
        self.instances_var = tk.IntVar(value=4)
        self.browser_var = tk.StringVar(value="auto")
        self.auto_start_map_var = tk.BooleanVar(value=True)
        self.headless_workers_var = tk.BooleanVar(value=True)

        self.server_var = tk.StringVar(value="Server: stopped")
        self.base_url_var = tk.StringVar(value="Base URL: -")
        self.instances_live_var = tk.StringVar(value="Run instances alive: 0")
        self.instance_progress_summary_var = tk.StringVar(value="No instances launched yet.")

        self.ga_population_var = tk.IntVar(value=36)
        self.ga_generations_var = tk.IntVar(value=40)
        self.ga_endless_mode_var = tk.BooleanVar(value=False)
        self.ga_real_mode_var = tk.BooleanVar(value=True)
        self.ga_eval_seconds_var = tk.DoubleVar(value=10.0)
        self.ga_time_scale_var = tk.DoubleVar(value=3.0)
        self.ga_mutation_rate_var = tk.DoubleVar(value=0.08)
        self.ga_mutation_sigma_var = tk.DoubleVar(value=0.22)
        self.ga_elites_var = tk.IntVar(value=2)

        self.ga_fall_event_penalty_var = tk.DoubleVar(value=14000.0)
        self.ga_fall_frame_penalty_var = tk.DoubleVar(value=220.0)
        self.ga_fall_depth_penalty_var = tk.DoubleVar(value=3200.0)
        self.ga_reset_penalty_var = tk.DoubleVar(value=160.0)
        self.ga_stall_penalty_var = tk.DoubleVar(value=8.0)
        self.ga_hard_fail_penalty_var = tk.DoubleVar(value=150000.0)

        self.gen_var = tk.StringVar(value="-")
        self.candidate_var = tk.StringVar(value="-")
        self.best_fitness_var = tk.StringVar(value="-")
        self.best_checkpoint_var = tk.StringVar(value="-")
        self.best_finish_var = tk.StringVar(value="-")
        self.best_finish_time_var = tk.StringVar(value="-")
        self.eta_var = tk.StringVar(value="-")
        self.race_completion_eta_var = tk.StringVar(value="-")
        self.evals_min_var = tk.StringVar(value="0.00")
        self.track_progress_var = tk.StringVar(value="-")
        self.next_checkpoint_var = tk.StringVar(value="-")
        self.completed_checkpoints_var = tk.StringVar(value="-")
        self.first_cp_progress_var = tk.StringVar(value="-")
        self.first_cp_distance_var = tk.StringVar(value="-")
        self.first_cp_reached_var = tk.StringVar(value="-")
        self.progress_summary_var = tk.StringVar(value="Waiting for training data.")
        self.track_progress_bar_var = tk.DoubleVar(value=0.0)
        self.leg_progress_bar_var = tk.DoubleVar(value=0.0)
        self.completion_confidence_bar_var = tk.DoubleVar(value=0.0)
        self.avg_speed_var = tk.StringVar(value="-")
        self.falls_var = tk.StringVar(value="-")
        self.min_y_var = tk.StringVar(value="-")
        self.trainer_state_var = tk.StringVar(value="Trainer: idle")
        self.live_game_status_var = tk.StringVar(value="No live game window yet.")

        self.autosave_enabled_var = tk.BooleanVar(value=True)
        self.autosave_status_var = tk.StringVar(value="Autosave: pending")
        self.autosave_last_var = tk.StringVar(value="-")
        self.autosave_max_count_var = tk.IntVar(value=20)

        self.save_label_var = tk.StringVar(value="summer1_session")
        self._cached_hardware_profile: tuple[int, float, bool] | None = None
        self.real_eval_run_id: str | None = None
        self.real_eval_run_ids: list[str] = []
        self.real_eval_prepared_by_run: dict[str, bool] = {}
        self.real_eval_prepare_retry_after_ts_by_run: dict[str, float] = {}
        self._last_graph_draw_ts = 0.0
        self._last_instance_panel_refresh_ts = 0.0
        self.summer1_overlay_points = self._resample_polyline(
            self.SUMMER1_OVERLAY_ANCHORS,
            self.SUMMER1_OVERLAY_SAMPLES,
        )

    def _build_ui(self) -> None:
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill=tk.BOTH, expand=True)

        header = ttk.Frame(outer)
        header.pack(fill=tk.X)

        title = ttk.Label(
            header,
            text="PolyTrack Python Control Center",
            font=("Helvetica", 18, "bold"),
        )
        title.pack(anchor=tk.W)

        subtitle = ttk.Label(
            header,
            text=(
                "All orchestration is Python-native: launcher, GA loop, graphs, save/load. "
                "Each run opens in its own browser window."
            ),
        )
        subtitle.pack(anchor=tk.W, pady=(2, 8))

        self.notebook = ttk.Notebook(outer)
        self.notebook.pack(fill=tk.BOTH, expand=True)

        self.tab_launch = ttk.Frame(self.notebook, padding=10)
        self.tab_train = ttk.Frame(self.notebook, padding=10)
        self.tab_graphs = ttk.Frame(self.notebook, padding=10)
        self.tab_progress = ttk.Frame(self.notebook, padding=10)

        self.notebook.add(self.tab_launch, text="Launch")
        self.notebook.add(self.tab_train, text="Trainer")
        self.notebook.add(self.tab_graphs, text="Graphs")
        self.notebook.add(self.tab_progress, text="Progress")

        self._build_launch_tab()
        self._build_train_tab()
        self._build_graph_tab()
        self._build_progress_tab()

        status = ttk.Frame(outer)
        status.pack(fill=tk.X, pady=(8, 0))
        ttk.Label(status, textvariable=self.server_var).pack(anchor=tk.W)
        ttk.Label(status, textvariable=self.base_url_var).pack(anchor=tk.W, pady=(2, 0))
        ttk.Label(status, textvariable=self.instances_live_var).pack(anchor=tk.W, pady=(2, 0))
        ttk.Label(status, textvariable=self.trainer_state_var).pack(anchor=tk.W, pady=(2, 0))

        log_box = ttk.LabelFrame(outer, text="Log", padding=8)
        log_box.pack(fill=tk.BOTH, expand=False, pady=(8, 0))

        self.log_text = tk.Text(log_box, wrap="word", height=10, font=("Menlo", 11))
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _build_launch_tab(self) -> None:
        left = ttk.LabelFrame(self.tab_launch, text="Run Windows", padding=10)
        left.pack(fill=tk.X)

        row = ttk.Frame(left)
        row.pack(fill=tk.X)

        ttk.Label(row, text="Track profile").grid(row=0, column=0, sticky="w")
        ttk.Entry(row, textvariable=self.track_var, width=20).grid(row=1, column=0, sticky="w")

        ttk.Label(row, text="Instances").grid(row=0, column=1, sticky="w", padx=(14, 0))
        ttk.Spinbox(row, from_=1, to=12, textvariable=self.instances_var, width=8).grid(
            row=1,
            column=1,
            sticky="w",
            padx=(14, 0),
        )

        ttk.Label(row, text="Browser").grid(row=0, column=2, sticky="w", padx=(14, 0))
        ttk.Combobox(
            row,
            textvariable=self.browser_var,
            values=["auto", "chrome", "chromium", "edge", "firefox", "default"],
            state="readonly",
            width=14,
        ).grid(row=1, column=2, sticky="w", padx=(14, 0))

        ttk.Checkbutton(
            left,
            text="Auto-start selected track (Play -> track -> Play) using Selenium",
            variable=self.auto_start_map_var,
        ).pack(anchor=tk.W, pady=(10, 0))
        ttk.Checkbutton(
            left,
            text="Run worker windows headless (keep run1 as visible main window)",
            variable=self.headless_workers_var,
        ).pack(anchor=tk.W, pady=(6, 0))

        buttons = ttk.Frame(left)
        buttons.pack(fill=tk.X, pady=(12, 0))

        ttk.Button(buttons, text="Start Server", command=self.start_server).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Launch Windows", command=self.launch_windows).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Relaunch", command=self.relaunch_windows).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Close Windows", command=self.close_windows).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Stop Server", command=self.stop_server).pack(side=tk.LEFT, padx=(8, 0))

        note = ttk.Label(
            left,
            text=(
                "Each run is launched as an individual browser window with its own temporary profile. "
                "Track defaults to summer1. Auto-start requires Selenium + Chromium/Edge. "
                "Recommended mode keeps run1 visible and runs all worker instances headless."
            ),
        )
        note.pack(anchor=tk.W, pady=(10, 0))

        quick = ttk.LabelFrame(self.tab_launch, text="Quick Start (Anyone Can Follow)", padding=10)
        quick.pack(fill=tk.X, pady=(10, 0))
        quick_text = (
            "1) Click Start Server\\n"
            "2) Click Launch Windows (keep Auto-start enabled)\\n"
            "3) Wait for each browser window to enter the run\\n"
            "4) Go to Trainer tab and click Start Training\\n"
            "5) Use Pause + Show Best to pause trainer and replay the current best live in the main run window\\n"
            "6) Use Progress tab to save/load everything between runs"
        )
        ttk.Label(quick, text=quick_text, justify=tk.LEFT).pack(anchor=tk.W)

        progress_box = ttk.LabelFrame(
            self.tab_launch,
            text="Instance Progress (Main + Headless Workers)",
            padding=10,
        )
        progress_box.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

        tree_wrap = ttk.Frame(progress_box)
        tree_wrap.pack(fill=tk.BOTH, expand=True)
        columns = ("run", "mode", "status", "progress", "detail")
        self.instance_progress_tree = ttk.Treeview(tree_wrap, columns=columns, show="headings", height=8)
        self.instance_progress_tree.heading("run", text="Run")
        self.instance_progress_tree.heading("mode", text="Mode")
        self.instance_progress_tree.heading("status", text="Status")
        self.instance_progress_tree.heading("progress", text="Progress")
        self.instance_progress_tree.heading("detail", text="Detail")
        self.instance_progress_tree.column("run", width=80, anchor="w")
        self.instance_progress_tree.column("mode", width=110, anchor="w")
        self.instance_progress_tree.column("status", width=110, anchor="w")
        self.instance_progress_tree.column("progress", width=100, anchor="e")
        self.instance_progress_tree.column("detail", width=680, anchor="w")
        self.instance_progress_tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        tree_scroll = ttk.Scrollbar(tree_wrap, orient="vertical", command=self.instance_progress_tree.yview)
        tree_scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.instance_progress_tree.configure(yscrollcommand=tree_scroll.set)

        ttk.Label(progress_box, textvariable=self.instance_progress_summary_var).pack(anchor=tk.W, pady=(8, 0))

    def _build_train_tab(self) -> None:
        config = ttk.LabelFrame(self.tab_train, text="Python GA Configuration", padding=10)
        config.pack(fill=tk.X)

        grid = ttk.Frame(config)
        grid.pack(fill=tk.X)

        def add_number(label: str, var: tk.Variable, row: int, col: int, width: int = 12) -> None:
            ttk.Label(grid, text=label).grid(row=row * 2, column=col, sticky="w", padx=(12 if col else 0, 0))
            ttk.Entry(grid, textvariable=var, width=width).grid(
                row=row * 2 + 1,
                column=col,
                sticky="w",
                padx=(12 if col else 0, 0),
            )

        add_number("Population", self.ga_population_var, 0, 0)
        add_number("Generations", self.ga_generations_var, 0, 1)
        add_number("Eval Seconds", self.ga_eval_seconds_var, 0, 2)
        add_number("Time Scale", self.ga_time_scale_var, 0, 3)

        add_number("Mutation Rate", self.ga_mutation_rate_var, 1, 0)
        add_number("Mutation Sigma", self.ga_mutation_sigma_var, 1, 1)
        add_number("Elites", self.ga_elites_var, 1, 2)

        add_number("Fall Event Penalty", self.ga_fall_event_penalty_var, 2, 0)
        add_number("Fall Frame Penalty", self.ga_fall_frame_penalty_var, 2, 1)
        add_number("Fall Depth Penalty", self.ga_fall_depth_penalty_var, 2, 2)

        add_number("Reset Penalty", self.ga_reset_penalty_var, 3, 0)
        add_number("Stall Penalty", self.ga_stall_penalty_var, 3, 1)
        add_number("Hard Fail Penalty", self.ga_hard_fail_penalty_var, 3, 2)

        ttk.Checkbutton(
            config,
            text="Endless generations mode (runs until Stop is pressed)",
            variable=self.ga_endless_mode_var,
        ).pack(anchor=tk.W, pady=(10, 0))
        ttk.Checkbutton(
            config,
            text="Real in-game telemetry evaluation (recommended; required for true Pause + Show Best replay)",
            variable=self.ga_real_mode_var,
        ).pack(anchor=tk.W, pady=(6, 0))
        ttk.Label(
            config,
            text=(
                "Real mode uses browser telemetry (checkpoint/speed/fall/depth/reset/stall/finish) "
                "and applies configured penalties directly. Synthetic mode is fallback only."
            ),
            wraplength=1000,
        ).pack(anchor=tk.W, pady=(6, 0))

        buttons = ttk.Frame(config)
        buttons.pack(fill=tk.X, pady=(12, 0))
        self.start_train_btn = ttk.Button(buttons, text="Start Training", command=self.start_training)
        self.start_train_btn.pack(side=tk.LEFT)
        self.stop_train_btn = ttk.Button(buttons, text="Stop Training", command=self.stop_training)
        self.stop_train_btn.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(
            buttons,
            text="Apply Recommended Settings",
            command=self.apply_recommended_settings,
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(
            buttons,
            text="Pause + Show Best",
            command=self.pause_and_show_best,
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Reset History", command=self.reset_history).pack(side=tk.LEFT, padx=(8, 0))

        stats_box = ttk.LabelFrame(self.tab_train, text="Live Stats", padding=6)
        stats_box.pack(fill=tk.X, pady=(10, 0))

        stats_canvas = tk.Canvas(stats_box, height=220, highlightthickness=0, borderwidth=0)
        stats_scroll = ttk.Scrollbar(stats_box, orient="vertical", command=stats_canvas.yview)
        stats_canvas.configure(yscrollcommand=stats_scroll.set)
        stats_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        stats_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        stats = ttk.Frame(stats_canvas, padding=6)
        stats_window = stats_canvas.create_window((0, 0), window=stats, anchor="nw")

        def _sync_stats_canvas(_event=None) -> None:
            stats_canvas.configure(scrollregion=stats_canvas.bbox("all"))
            stats_canvas.itemconfigure(stats_window, width=stats_canvas.winfo_width())

        stats.bind("<Configure>", _sync_stats_canvas)
        stats_canvas.bind("<Configure>", _sync_stats_canvas)

        def _on_stats_wheel(event) -> None:
            try:
                if getattr(event, "delta", 0):
                    stats_canvas.yview_scroll(int(-event.delta / 120), "units")
                elif getattr(event, "num", None) == 4:
                    stats_canvas.yview_scroll(-1, "units")
                elif getattr(event, "num", None) == 5:
                    stats_canvas.yview_scroll(1, "units")
            except Exception:
                pass

        stats_canvas.bind("<MouseWheel>", _on_stats_wheel)
        stats_canvas.bind("<Button-4>", _on_stats_wheel)
        stats_canvas.bind("<Button-5>", _on_stats_wheel)

        def kv_row(container: ttk.Widget, key: str, var: tk.Variable, row_idx: int) -> None:
            ttk.Label(container, text=key).grid(row=row_idx, column=0, sticky="w")
            ttk.Label(container, textvariable=var, font=("Menlo", 11, "bold")).grid(
                row=row_idx,
                column=1,
                sticky="e",
                padx=(14, 0),
            )

        kv_row(stats, "Generation", self.gen_var, 0)
        kv_row(stats, "Candidate", self.candidate_var, 1)
        kv_row(stats, "ETA to Completion", self.eta_var, 2)
        kv_row(stats, "ETA to First Race Completion (trend)", self.race_completion_eta_var, 3)
        kv_row(stats, "Evals / Min", self.evals_min_var, 4)
        kv_row(stats, "Best Fitness", self.best_fitness_var, 5)
        kv_row(stats, "Best Checkpoint", self.best_checkpoint_var, 6)
        kv_row(stats, "Best Finish Frame", self.best_finish_var, 7)
        kv_row(stats, "Best Finish Time (recorded s)", self.best_finish_time_var, 8)
        kv_row(stats, "Current Track Progress", self.track_progress_var, 9)
        kv_row(stats, "Next Checkpoint", self.next_checkpoint_var, 10)
        kv_row(stats, "Cleared Checkpoints", self.completed_checkpoints_var, 11)
        kv_row(stats, "Current Leg Progress", self.first_cp_progress_var, 12)
        kv_row(stats, "Dist to Next CP (%)", self.first_cp_distance_var, 13)
        kv_row(stats, "Leg Complete", self.first_cp_reached_var, 14)
        kv_row(stats, "Current Avg Speed", self.avg_speed_var, 15)
        kv_row(stats, "Current Fall Events", self.falls_var, 16)
        kv_row(stats, "Current Min Y", self.min_y_var, 17)

        viewer_controls = ttk.Frame(stats)
        viewer_controls.grid(row=18, column=0, columnspan=2, sticky="we", pady=(8, 0))
        ttk.Button(viewer_controls, text="Show Live Game Window", command=self.show_live_game_window).pack(
            side=tk.LEFT
        )
        ttk.Button(viewer_controls, text="Replay Best Now", command=self.pause_and_show_best).pack(
            side=tk.LEFT, padx=(8, 0)
        )
        ttk.Label(stats, textvariable=self.live_game_status_var, wraplength=860).grid(
            row=19, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )

        stats.grid_columnconfigure(0, weight=1)

        progress_view = ttk.LabelFrame(self.tab_train, text="Progress View (Beyond Graphs)", padding=10)
        progress_view.pack(fill=tk.X, pady=(10, 0))

        def add_bar(row_idx: int, label: str, var: tk.DoubleVar) -> None:
            ttk.Label(progress_view, text=label).grid(row=row_idx, column=0, sticky="w")
            ttk.Progressbar(
                progress_view,
                orient="horizontal",
                mode="determinate",
                maximum=100.0,
                variable=var,
                length=440,
            ).grid(row=row_idx, column=1, sticky="we", padx=(12, 0))

        add_bar(0, "Race Progress", self.track_progress_bar_var)
        add_bar(1, "Current Checkpoint Leg Progress", self.leg_progress_bar_var)
        add_bar(2, "Completion Confidence", self.completion_confidence_bar_var)
        ttk.Label(progress_view, textvariable=self.progress_summary_var, wraplength=900).grid(
            row=3,
            column=0,
            columnspan=2,
            sticky="w",
            pady=(8, 0),
        )
        progress_view.grid_columnconfigure(1, weight=1)

        best_box = ttk.LabelFrame(self.tab_train, text="Best Genome", padding=8)
        best_box.pack(fill=tk.BOTH, expand=True, pady=(10, 0))
        self.best_genome_text = tk.Text(best_box, wrap="word", height=8, font=("Menlo", 10))
        self.best_genome_text.pack(fill=tk.BOTH, expand=True)
        self.best_genome_text.insert("1.0", "(no genome yet)")

    def _build_graph_tab(self) -> None:
        frame = ttk.Frame(self.tab_graphs)
        frame.pack(fill=tk.BOTH, expand=True)

        overlay_box = ttk.LabelFrame(frame, text="Summer1 Top-Down Best Distance Overlay", padding=8)
        overlay_box.pack(fill=tk.BOTH, expand=False)
        ttk.Label(
            overlay_box,
            text=(
                "Simple Summer1 top-down view. Cyan path shows the current best run distance; "
                "marker label shows time (finish time when solved, otherwise a pace estimate)."
            ),
            wraplength=980,
        ).pack(anchor=tk.W, pady=(0, 6))
        self.canvas_summer1_overlay = tk.Canvas(
            overlay_box,
            width=1080,
            height=300,
            bg="#081015",
            highlightthickness=1,
            highlightbackground="#1f3744",
        )
        self.canvas_summer1_overlay.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            frame,
            text=(
                "Graphs use edge-zoomed X scaling (exponential-like) so early and late training behavior "
                "are both easier to inspect."
            ),
        ).pack(anchor=tk.W, pady=(10, 6))

        self.canvas_fitness = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)
        self.canvas_checkpoint = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)
        self.canvas_finish = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)
        self.canvas_pace = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)

        self.canvas_fitness.pack(fill=tk.X, pady=(0, 8))
        self.canvas_checkpoint.pack(fill=tk.X, pady=(0, 8))
        self.canvas_finish.pack(fill=tk.X, pady=(0, 8))
        self.canvas_pace.pack(fill=tk.X, pady=(0, 0))

        self.canvas_summer1_overlay.bind("<Configure>", lambda _event: self._draw_summer1_overlay())
        self._draw_all_graphs()

    def _build_progress_tab(self) -> None:
        top = ttk.LabelFrame(self.tab_progress, text="Snapshots", padding=10)
        top.pack(fill=tk.BOTH, expand=True)

        row = ttk.Frame(top)
        row.pack(fill=tk.X)

        ttk.Label(row, text="Save label").grid(row=0, column=0, sticky="w")
        ttk.Entry(row, textvariable=self.save_label_var, width=28).grid(row=1, column=0, sticky="w")

        ttk.Label(row, text="Track folder").grid(row=0, column=1, sticky="w", padx=(12, 0))
        self.progress_track_var = tk.StringVar(value="progress/summer1")
        ttk.Label(row, textvariable=self.progress_track_var, font=("Menlo", 10, "bold")).grid(
            row=1,
            column=1,
            sticky="w",
            padx=(12, 0),
        )

        buttons = ttk.Frame(top)
        buttons.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(buttons, text="Save Snapshot", command=self.save_snapshot).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Load Selected", command=self.load_selected_snapshot).pack(
            side=tk.LEFT,
            padx=(8, 0),
        )
        ttk.Button(buttons, text="Refresh", command=self._refresh_snapshot_list).pack(side=tk.LEFT, padx=(8, 0))

        autosave = ttk.LabelFrame(top, text="Autosave", padding=8)
        autosave.pack(fill=tk.X, pady=(10, 0))
        ttk.Checkbutton(
            autosave,
            text="Enable autosave every 5 minutes",
            variable=self.autosave_enabled_var,
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(autosave, text="Max autosaves per track").grid(row=0, column=1, sticky="w", padx=(12, 0))
        ttk.Spinbox(autosave, from_=1, to=200, textvariable=self.autosave_max_count_var, width=8).grid(
            row=0,
            column=2,
            sticky="w",
            padx=(6, 0),
        )
        ttk.Label(autosave, textvariable=self.autosave_status_var, font=("Menlo", 10, "bold")).grid(
            row=1,
            column=0,
            sticky="w",
            pady=(6, 0),
        )
        ttk.Label(autosave, text="Last autosave").grid(row=1, column=1, sticky="w", padx=(12, 0), pady=(6, 0))
        ttk.Label(autosave, textvariable=self.autosave_last_var, font=("Menlo", 10, "bold")).grid(
            row=1,
            column=2,
            sticky="w",
            padx=(6, 0),
            pady=(6, 0),
        )

        list_frame = ttk.Frame(top)
        list_frame.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

        self.snapshot_listbox = tk.Listbox(list_frame, font=("Menlo", 10), height=16)
        self.snapshot_listbox.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.snapshot_listbox.yview)
        scroll.pack(side=tk.RIGHT, fill=tk.Y)
        self.snapshot_listbox.configure(yscrollcommand=scroll.set)

        note = ttk.Label(
            top,
            text=(
                "Saved payload includes launch settings, GA config, full trainer snapshot, "
                "graph histories, and current best metrics. Autosaves write to autosaves/<track>/ "
                "every 5 minutes and keep only the newest N files."
            ),
        )
        note.pack(anchor=tk.W, pady=(10, 0))

    def _bind_events(self) -> None:
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def log(self, message: str) -> None:
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        line = f"[{stamp}] {message}"
        try:
            with open(self.log_file_path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
        except Exception:
            pass
        if hasattr(self, "log_text"):
            self.log_text.insert(tk.END, line + "\n")
            self.log_text.see(tk.END)

    def _log_error_event(
        self,
        code: str,
        message: str,
        extra: dict[str, object] | None = None,
    ) -> None:
        payload: dict[str, object] = {
            "ts": datetime.datetime.now().isoformat(timespec="seconds"),
            "code": str(code),
            "message": str(message),
            "track": ProgressStore.sanitize_track(self.track_var.get()) if hasattr(self, "track_var") else "summer1",
            "browser_choice": (self.browser_var.get().strip() or "auto") if hasattr(self, "browser_var") else "auto",
            "instances": int(self.instances_var.get()) if hasattr(self, "instances_var") else 0,
            "real_mode": bool(self.ga_real_mode_var.get()) if hasattr(self, "ga_real_mode_var") else True,
        }
        if extra:
            payload["extra"] = extra
        try:
            line = json.dumps(payload, ensure_ascii=True, default=str)
            with self.error_log_lock:
                with open(self.error_log_path, "a", encoding="utf-8") as handle:
                    handle.write(line + "\n")
        except Exception:
            pass

    def _queue_log(self, message: str) -> None:
        self.log_events.put(message)
        lowered = str(message).lower()
        error_markers = (
            "auto-start failed",
            "auto-start thread timeout",
            "focus/prepare did not confirm",
            "live evaluation error",
            "live evaluation hard-timeout",
            "live evaluator returned no result",
            "could not confirm active map telemetry during preflight",
            "could not prepare a selenium-backed",
            "real telemetry mode could not prepare",
            "telemetry timeout",
        )
        if any(marker in lowered for marker in error_markers):
            self._log_error_event("runtime_log_error", message)

    # ---------- server + run windows ----------

    def start_server(self) -> None:
        base = self.server.start()
        self.server_var.set("Server: running")
        self.base_url_var.set(f"Base URL: {base}")
        self.log(f"Static server started at {base}")

    def stop_server(self) -> None:
        self.server.stop()
        self.server_var.set("Server: stopped")
        self.base_url_var.set("Base URL: -")
        self.log("Static server stopped")

    @staticmethod
    def _detect_total_ram_gb() -> float:
        try:
            system = platform.system().lower()
            if system == "darwin":
                out = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, timeout=1.5).strip()
                mem_bytes = int(out)
                if mem_bytes > 0:
                    return float(mem_bytes) / float(1024 ** 3)
            if system == "linux":
                with open("/proc/meminfo", "r", encoding="utf-8") as fh:
                    for line in fh:
                        if not line.startswith("MemTotal:"):
                            continue
                        parts = line.split()
                        if len(parts) >= 2:
                            kb = int(parts[1])
                            return float(kb) / (1024.0 * 1024.0)
                        break
        except Exception:
            pass
        try:
            page_size = int(os.sysconf("SC_PAGE_SIZE"))
            pages = int(os.sysconf("SC_PHYS_PAGES"))
            if page_size > 0 and pages > 0:
                return float(page_size * pages) / float(1024 ** 3)
        except Exception:
            pass
        return 8.0

    def _hardware_profile(self) -> tuple[int, float, bool]:
        cached = self._cached_hardware_profile
        if cached is not None:
            return cached
        cores = max(2, int(os.cpu_count() or 8))
        ram_gb = max(2.0, min(512.0, float(self._detect_total_ram_gb())))
        apple_silicon = platform.system().lower() == "darwin" and platform.machine().lower() in {"arm64", "aarch64"}
        self._cached_hardware_profile = (cores, ram_gb, apple_silicon)
        return self._cached_hardware_profile

    def _recommended_parallel_eval_limit(self) -> int:
        cores, ram_gb, apple_silicon = self._hardware_profile()
        reserve_gb = 3.2 if ram_gb <= 8.8 else (3.8 if ram_gb <= 16.0 else 4.5)
        per_window_gb = 0.92 if ram_gb <= 8.8 else (0.82 if ram_gb <= 16.0 else 0.75)
        ram_budget = max(1.0, ram_gb - reserve_gb)
        max_by_ram = max(1, int(ram_budget / max(0.35, per_window_gb)))

        cpu_headroom = 2 if ram_gb <= 8.8 else 1
        max_by_cpu = max(1, cores - cpu_headroom)
        if apple_silicon and ram_gb <= 8.8:
            max_by_cpu = min(max_by_cpu, 6)

        return max(1, min(12, max_by_ram, max_by_cpu))

    def _hardware_scaled_training_params(self, *, windows: int | None = None) -> dict[str, float | int]:
        _cores, ram_gb, apple_silicon = self._hardware_profile()
        recommended_windows = self._recommended_parallel_eval_limit()
        if windows is None:
            effective_windows = recommended_windows
        else:
            effective_windows = max(1, min(12, int(windows)))
        effective_windows = min(effective_windows, recommended_windows)

        low_mem = ram_gb <= 8.8
        mid_mem = (ram_gb > 8.8) and (ram_gb <= 12.5)

        if low_mem:
            pop_per_worker = 10
            pop_cap = 84
            eval_seconds = 8.3
            time_scale = 8.6
            mutation_rate = 0.12
            mutation_sigma = 0.36
        elif mid_mem:
            pop_per_worker = 11
            pop_cap = 124
            eval_seconds = 8.9
            time_scale = 8.2
            mutation_rate = 0.11
            mutation_sigma = 0.34
        else:
            pop_per_worker = 12
            pop_cap = 176
            eval_seconds = 9.3
            time_scale = 7.8
            mutation_rate = 0.10
            mutation_sigma = 0.32

        if effective_windows >= 6:
            eval_seconds = max(6.8, eval_seconds - 0.5)
            time_scale = min(10.5, time_scale + 0.4)
        elif effective_windows <= 3:
            eval_seconds = min(10.8, eval_seconds + 0.4)

        if apple_silicon and low_mem:
            mutation_sigma = max(0.30, mutation_sigma - 0.01)

        population = max(24, min(pop_cap, int(effective_windows * pop_per_worker)))
        elites = max(2, min(16, population // (20 if low_mem else 18)))

        return {
            "windows": int(effective_windows),
            "population": int(population),
            "elites": int(elites),
            "eval_seconds": float(eval_seconds),
            "time_scale": float(time_scale),
            "mutation_rate": float(mutation_rate),
            "mutation_sigma": float(mutation_sigma),
        }

    def _scale_config_for_hardware(self, *, cfg: GAConfig, worker_windows: int) -> GAConfig:
        scaled = self._hardware_scaled_training_params(windows=worker_windows)
        raw = asdict(cfg)
        raw["population"] = int(scaled["population"])
        raw["elites"] = int(scaled["elites"])
        raw["eval_seconds"] = float(scaled["eval_seconds"])
        raw["time_scale"] = float(scaled["time_scale"])
        raw["mutation_rate"] = float(scaled["mutation_rate"])
        raw["mutation_sigma"] = float(scaled["mutation_sigma"])
        return GAConfig(**raw).normalized()

    def _collect_launch(self) -> tuple[str, int, str] | None:
        track = ProgressStore.sanitize_track(self.track_var.get())
        self.track_var.set(track)

        try:
            runs = int(self.instances_var.get())
        except Exception:
            messagebox.showerror("Invalid instances", "Instances must be an integer.")
            return None
        runs = max(1, min(12, runs))
        recommended_limit = self._recommended_parallel_eval_limit()
        if runs > recommended_limit:
            self.log(
                f"Hardware scaling: clamping requested instances from {runs} to {recommended_limit} "
                "for stable throughput on this machine."
            )
            runs = recommended_limit
        self.instances_var.set(runs)

        browser = self.browser_var.get().strip() or "auto"
        return track, runs, browser

    def _ensure_trainer_stopped_for_window_ops(self) -> bool:
        if self.trainer_thread is None or not self.trainer_thread.is_alive():
            return True
        self.log("Stopping trainer before changing run windows...")
        self.trainer_stop_event.set()
        try:
            self.trainer_thread.join(timeout=4.0)
        except Exception:
            pass
        if self.trainer_thread is not None and self.trainer_thread.is_alive():
            self.log("Trainer is still shutting down; wait a moment and try again.")
            return False
        self.real_eval_run_ids = []
        self.real_eval_prepared_by_run.clear()
        self.real_eval_prepare_retry_after_ts_by_run.clear()
        self.start_train_btn.configure(state=tk.NORMAL)
        self.stop_train_btn.configure(state=tk.DISABLED)
        self.trainer_state_var.set("Trainer: idle")
        return True

    def launch_windows(self) -> None:
        if not self._ensure_trainer_stopped_for_window_ops():
            return
        launch = self._collect_launch()
        if launch is None:
            return

        track, runs, browser = launch
        self.log(
            f"Launching {runs} run instance(s) on {track} "
            f"({'main+headless workers' if self.headless_workers_var.get() else 'all visible'})."
        )
        base = self.server.start()
        self.server_var.set("Server: running")
        self.base_url_var.set(f"Base URL: {base}")

        launched = self.browser.launch_runs(
            base_url=base,
            browser_choice=browser,
            track=track,
            run_count=runs,
            auto_start_track=bool(self.auto_start_map_var.get()),
            headless_workers=bool(self.headless_workers_var.get()),
        )
        self.instances_live_var.set(f"Run instances alive: {self.browser.running_count()}")
        self.log(f"Launched {len(launched)} run instances for track={track}")
        self._refresh_instance_progress_panel()

    def relaunch_windows(self) -> None:
        self.launch_windows()

    def close_windows(self) -> None:
        if not self._ensure_trainer_stopped_for_window_ops():
            return
        self.browser.stop_all()
        self.instances_live_var.set("Run instances alive: 0")
        self.log("Closed all run instances")
        self._refresh_instance_progress_panel()

    # ---------- trainer ----------

    def _collect_ga_config(self) -> GAConfig | None:
        try:
            cfg = GAConfig(
                population=int(self.ga_population_var.get()),
                generations=int(self.ga_generations_var.get()),
                endless_mode=bool(self.ga_endless_mode_var.get()),
                real_mode=bool(self.ga_real_mode_var.get()),
                eval_seconds=float(self.ga_eval_seconds_var.get()),
                time_scale=float(self.ga_time_scale_var.get()),
                mutation_rate=float(self.ga_mutation_rate_var.get()),
                mutation_sigma=float(self.ga_mutation_sigma_var.get()),
                elites=int(self.ga_elites_var.get()),
                fall_event_penalty=float(self.ga_fall_event_penalty_var.get()),
                fall_frame_penalty=float(self.ga_fall_frame_penalty_var.get()),
                fall_depth_penalty=float(self.ga_fall_depth_penalty_var.get()),
                reset_frame_penalty=float(self.ga_reset_penalty_var.get()),
                stall_frame_penalty=float(self.ga_stall_penalty_var.get()),
                hard_fail_penalty=float(self.ga_hard_fail_penalty_var.get()),
            ).normalized()
        except Exception as err:
            messagebox.showerror("Invalid GA config", str(err))
            return None

        self.ga_population_var.set(cfg.population)
        self.ga_generations_var.set(cfg.generations)
        self.ga_endless_mode_var.set(cfg.endless_mode)
        self.ga_real_mode_var.set(cfg.real_mode)
        self.ga_eval_seconds_var.set(cfg.eval_seconds)
        self.ga_time_scale_var.set(cfg.time_scale)
        self.ga_mutation_rate_var.set(cfg.mutation_rate)
        self.ga_mutation_sigma_var.set(cfg.mutation_sigma)
        self.ga_elites_var.set(cfg.elites)

        self.ga_fall_event_penalty_var.set(cfg.fall_event_penalty)
        self.ga_fall_frame_penalty_var.set(cfg.fall_frame_penalty)
        self.ga_fall_depth_penalty_var.set(cfg.fall_depth_penalty)
        self.ga_reset_penalty_var.set(cfg.reset_frame_penalty)
        self.ga_stall_penalty_var.set(cfg.stall_frame_penalty)
        self.ga_hard_fail_penalty_var.set(cfg.hard_fail_penalty)
        return cfg

    def apply_recommended_settings(self) -> None:
        cores, ram_gb, apple_silicon = self._hardware_profile()
        scaled = self._hardware_scaled_training_params(windows=self._recommended_parallel_eval_limit())
        windows = int(scaled["windows"])
        population = int(scaled["population"])
        elites = int(scaled["elites"])
        eval_seconds = float(scaled["eval_seconds"])
        time_scale = float(scaled["time_scale"])
        mutation_rate = float(scaled["mutation_rate"])
        mutation_sigma = float(scaled["mutation_sigma"])

        self.instances_var.set(windows)
        self.browser_var.set("auto")
        self.auto_start_map_var.set(True)
        self.headless_workers_var.set(windows > 1)

        self.ga_population_var.set(population)
        self.ga_generations_var.set(200)
        self.ga_endless_mode_var.set(True)
        self.ga_real_mode_var.set(True)
        self.ga_eval_seconds_var.set(eval_seconds)
        self.ga_time_scale_var.set(time_scale)
        self.ga_mutation_rate_var.set(mutation_rate)
        self.ga_mutation_sigma_var.set(mutation_sigma)
        self.ga_elites_var.set(elites)

        # Exploration-first profile: avoid over-penalizing risky shortcuts/jumps.
        self.ga_fall_event_penalty_var.set(14_000.0)
        self.ga_fall_frame_penalty_var.set(220.0)
        self.ga_fall_depth_penalty_var.set(3_200.0)
        self.ga_reset_penalty_var.set(160.0)
        self.ga_stall_penalty_var.set(8.0)
        self.ga_hard_fail_penalty_var.set(150_000.0)

        self.log(
            "Applied hardware-aware recommendations: "
            f"cores={cores}, ram={ram_gb:.1f}GB, "
            f"windows={windows} (run1 visible + workers headless), population={population}, elites={elites}, "
            f"eval_seconds={eval_seconds:.1f}, time_scale={time_scale:.1f}, "
            f"mutation_rate={mutation_rate:.3f}, mutation_sigma={mutation_sigma:.3f}, "
            f"{'apple-silicon profile' if apple_silicon else 'generic profile'}, endless mode=on."
        )

    @staticmethod
    def _live_penalty_payload(cfg: GAConfig) -> dict[str, float]:
        return {
            "fall_event_penalty": float(cfg.fall_event_penalty),
            "fall_frame_penalty": float(cfg.fall_frame_penalty),
            "fall_depth_penalty": float(cfg.fall_depth_penalty),
            "reset_frame_penalty": float(cfg.reset_frame_penalty),
            "stall_frame_penalty": float(cfg.stall_frame_penalty),
            "hard_fail_penalty": float(cfg.hard_fail_penalty),
        }

    def _current_live_penalties(self) -> dict[str, float]:
        defaults = GAConfig().normalized()

        def as_float(var: tk.Variable, fallback: float) -> float:
            try:
                value = float(var.get())
            except Exception:
                value = fallback
            if not math.isfinite(value):
                return fallback
            return max(0.0, min(2_000_000.0, value))

        return {
            "fall_event_penalty": as_float(self.ga_fall_event_penalty_var, defaults.fall_event_penalty),
            "fall_frame_penalty": as_float(self.ga_fall_frame_penalty_var, defaults.fall_frame_penalty),
            "fall_depth_penalty": as_float(self.ga_fall_depth_penalty_var, defaults.fall_depth_penalty),
            "reset_frame_penalty": as_float(self.ga_reset_penalty_var, defaults.reset_frame_penalty),
            "stall_frame_penalty": as_float(self.ga_stall_penalty_var, defaults.stall_frame_penalty),
            "hard_fail_penalty": as_float(self.ga_hard_fail_penalty_var, defaults.hard_fail_penalty),
        }

    def _pick_real_eval_run_ids(self) -> list[str]:
        if not self.browser.runs:
            return []

        def order_key(rid: str) -> tuple[int, str]:
            return (0 if rid == "run1" else 1, rid)

        visible_selenium = sorted(
            [
                run_id
                for run_id, run in self.browser.runs.items()
                if (run_id in self.browser.selenium_drivers and not run.headless)
            ],
            key=order_key,
        )
        headless_selenium = sorted(
            [
                run_id
                for run_id, run in self.browser.runs.items()
                if (run_id in self.browser.selenium_drivers and run.headless)
            ],
            key=order_key,
        )
        return visible_selenium + headless_selenium

    def _pick_real_eval_run_id(self) -> str | None:
        run_ids = self._pick_real_eval_run_ids()
        return run_ids[0] if run_ids else None

    def _prepare_real_eval_run_id(self, *, run_id: str, track: str) -> bool:
        ready = False
        try:
            ready = self.browser.focus_and_prepare_run(
                run_id=run_id,
                track=track,
                show_instructions=True,
                focus_window=False,
            )
        except Exception:
            ready = False
        if not ready:
            self.log(
                f"{run_id}: could not confirm active map telemetry during preflight. "
                "Auto-start may have failed."
            )
        return ready

    def _recover_real_eval_run(self, *, track: str) -> str | None:
        if not SELENIUM_AVAILABLE:
            self.log(
                "Real telemetry mode requires Selenium, but the Python Selenium package is not available "
                "in this environment."
            )
            return None

        selected_browser = (self.browser_var.get().strip().lower() or "auto")
        candidates: list[str] = []
        for choice in [selected_browser, "auto", "chrome", "chromium", "edge"]:
            if choice in {"auto", "chrome", "chromium", "edge"} and choice not in candidates:
                candidates.append(choice)

        base = self.server.start()
        self.server_var.set("Server: running")
        self.base_url_var.set(f"Base URL: {base}")

        for choice in candidates:
            spec = resolve_browser_spec(choice)
            if spec is None:
                self.log(f"Real mode recovery skipped browser={choice}: executable not found.")
                continue
            if spec.name not in {"chrome", "chromium", "edge"}:
                self.log(
                    f"Real mode recovery skipped browser={choice}: resolved to {spec.name}, "
                    "which cannot run Selenium telemetry mode."
                )
                continue

            self.log(f"Real mode recovery: relaunching a Selenium-backed main run (browser={choice}).")
            launched = self.browser.launch_runs(
                base_url=base,
                browser_choice=choice,
                track=track,
                run_count=1,
                auto_start_track=True,
                headless_workers=False,
            )
            self.instances_live_var.set(f"Run instances alive: {self.browser.running_count()}")
            self._refresh_instance_progress_panel()

            if not launched:
                self.log(f"Real mode recovery failed with browser={choice}: no run window launched.")
                continue

            run_id = self._pick_real_eval_run_id()
            if run_id is None:
                self.log(
                    f"Real mode recovery launched browser={choice}, but the resulting run "
                    "is not Selenium-backed."
                )
                continue

            if self._prepare_real_eval_run_id(run_id=run_id, track=track):
                self.browser_var.set(choice)
                self.log(f"Real mode recovery succeeded on {run_id} using browser={choice}.")
                return run_id

        return None

    def _ensure_real_eval_run(self, *, track: str) -> str | None:
        if not self._ensure_at_least_one_run_window():
            return None

        run_id = self._pick_real_eval_run_id()
        if run_id is not None:
            if self._prepare_real_eval_run_id(run_id=run_id, track=track):
                self.real_eval_prepared_by_run[run_id] = True
                self.real_eval_prepare_retry_after_ts_by_run[run_id] = 0.0
                return run_id
            # Do not hard-block real mode here: live evaluator can still recover control
            # by requesting ensure-control during evaluation.
            self.real_eval_prepared_by_run[run_id] = False
            self.real_eval_prepare_retry_after_ts_by_run[run_id] = time.time() + 35.0
            self.log(
                f"{run_id}: preflight did not confirm control-ready telemetry. "
                "Proceeding with live evaluator recovery."
            )
            return run_id

        self.log(
            "Real telemetry mode requires a Selenium-backed run window "
            "(browser auto/chrome/chromium/edge). Attempting automatic recovery."
        )

        recovered = self._recover_real_eval_run(track=track)
        if recovered is not None:
            self.real_eval_prepared_by_run[recovered] = True
            self.real_eval_prepare_retry_after_ts_by_run[recovered] = 0.0
            return recovered

        self.log(
            "Real telemetry mode could not prepare a Selenium-backed run automatically. "
            "Install Selenium and use Chrome/Chromium/Edge, then relaunch."
        )
        self._log_error_event(
            "real_eval_preflight_failed",
            "Could not prepare Selenium-backed run for real telemetry mode",
            {"track": track},
        )
        return None

    def _ensure_real_eval_runs(self, *, track: str) -> list[str]:
        primary = self._ensure_real_eval_run(track=track)
        if primary is None:
            self.real_eval_run_ids = []
            return []

        ordered: list[str] = []
        for run_id in [primary, *self._pick_real_eval_run_ids()]:
            if run_id and run_id not in ordered:
                ordered.append(run_id)

        if not ordered:
            ordered = [primary]

        self.real_eval_run_ids = list(ordered)
        for run_id in ordered:
            self.real_eval_prepared_by_run.setdefault(run_id, False)
            self.real_eval_prepare_retry_after_ts_by_run.setdefault(run_id, 0.0)
        return ordered

    def _live_result_to_metrics(self, *, result: dict[str, object], cfg: GAConfig, track: str) -> CandidateMetrics:
        def n_float(key: str, default: float = 0.0) -> float:
            try:
                value = float(result.get(key, default))
            except Exception:
                return default
            if not math.isfinite(value):
                return default
            return value

        def n_int(key: str, default: int = 0) -> int:
            try:
                return int(result.get(key, default))
            except Exception:
                return default

        max_checkpoint = max(0, n_int("maxCheckpoint", 0))
        total_checkpoints = 10
        checkpoint_span = 12
        checkpoints_cleared = int(max(0, min(total_checkpoints, max_checkpoint // checkpoint_span)))
        if checkpoints_cleared >= total_checkpoints:
            next_checkpoint_index = total_checkpoints
            checkpoint_leg_progress_pct = 100.0
            distance_to_next_checkpoint_pct = 0.0
        else:
            next_checkpoint_index = checkpoints_cleared + 1
            leg_start = checkpoints_cleared * checkpoint_span
            leg_end = next_checkpoint_index * checkpoint_span
            leg_ratio = (max_checkpoint - leg_start) / max(1.0, float(leg_end - leg_start))
            checkpoint_leg_progress_pct = max(0.0, min(100.0, leg_ratio * 100.0))
            distance_to_next_checkpoint_pct = max(0.0, 100.0 - checkpoint_leg_progress_pct)

        track_progress_pct = max(0.0, min(100.0, (max_checkpoint / 120.0) * 100.0))
        first_checkpoint_progress_pct = max(0.0, min(100.0, (max_checkpoint / 12.0) * 100.0))
        distance_to_first_checkpoint = max(0.0, (12.0 - max_checkpoint) / 12.0)

        finish_raw = result.get("finishFrame")
        finish_frame = None
        if finish_raw is not None:
            try:
                finish_frame = int(finish_raw)
            except Exception:
                finish_frame = None
        # Reject stale replay finish markers that do not match near-complete checkpoint progress.
        if finish_frame is not None and max_checkpoint < 108:
            finish_frame = None
        if finish_frame is not None:
            max_checkpoint = max(120, max_checkpoint)
            checkpoints_cleared = total_checkpoints
            next_checkpoint_index = total_checkpoints
            checkpoint_leg_progress_pct = 100.0
            distance_to_next_checkpoint_pct = 0.0
            track_progress_pct = 100.0
            first_checkpoint_progress_pct = 100.0
            distance_to_first_checkpoint = 0.0

        avg_speed = max(0.0, n_float("avgSpeed", 0.0))
        max_speed = max(0.0, n_float("maxSpeed", 0.0))
        distance_travelled = max(0.0, n_float("distanceTravelled", 0.0))
        max_distance_from_start = max(0.0, n_float("maxDistanceFromStart", 0.0))
        if max_checkpoint <= 3 and distance_travelled > 0.0:
            # In some in-game modes checkpoint index has a tiny range (0..3).
            # Derive a broader progress proxy from travelled distance.
            distance_cp_proxy = int(max(0.0, min(117.0, distance_travelled / 8.0)))
            max_checkpoint = max(max_checkpoint, distance_cp_proxy)
            checkpoints_cleared = int(max(0, min(total_checkpoints, max_checkpoint // checkpoint_span)))
            if checkpoints_cleared >= total_checkpoints:
                next_checkpoint_index = total_checkpoints
                checkpoint_leg_progress_pct = 100.0
                distance_to_next_checkpoint_pct = 0.0
            else:
                next_checkpoint_index = checkpoints_cleared + 1
                leg_start = checkpoints_cleared * checkpoint_span
                leg_end = next_checkpoint_index * checkpoint_span
                leg_ratio = (max_checkpoint - leg_start) / max(1.0, float(leg_end - leg_start))
                checkpoint_leg_progress_pct = max(0.0, min(100.0, leg_ratio * 100.0))
                distance_to_next_checkpoint_pct = max(0.0, 100.0 - checkpoint_leg_progress_pct)
            track_progress_pct = max(0.0, min(100.0, (max_checkpoint / 120.0) * 100.0))
            first_checkpoint_progress_pct = max(0.0, min(100.0, (max_checkpoint / 12.0) * 100.0))
            distance_to_first_checkpoint = max(0.0, (12.0 - max_checkpoint) / 12.0)
        collision_cost = max(0.0, n_float("collisionCost", 0.0))
        airborne_frames = max(0, n_int("airborneFrames", 0))
        off_track_frames = max(0, n_int("offTrackFrames", 0))
        fall_events = max(0, n_int("fallEvents", 0))
        min_y = n_float("minY", 0.0)
        reset_frames = max(0, n_int("resetFrames", 0))
        stall_frames = max(0, n_int("stallFrames", 0))
        hard_fail = bool(result.get("hardFail", False))

        fall_y = -5.2 if track == "summer1" else -4.0
        # Fallback fitness matches the JavaScript fitnessFromMetrics formula.
        progress_reward = (
            max_checkpoint * 17000.0
            + math.pow(max(0, max_checkpoint), 1.65) * 260.0
            + distance_travelled * 120.0
            + max_distance_from_start * 220.0
        )
        if max_checkpoint >= 55:
            progress_reward += (max_checkpoint - 55) * 3200.0
        # JS fitnessFromMetrics does not add separate checkpoint or stability bonuses;
        # keep these as zero so the fallback fitness matches JS scoring.
        checkpoint_reward = 0.0
        speed_reward = avg_speed * 110.0 + max_speed * 24.0
        stability_reward = 0.0
        finish_reward = 0.0
        if finish_frame is not None:
            finish_reward += 350000.0
            finish_reward -= max(0.0, float(finish_frame)) * 70.0

        penalty_total = 0.0
        penalty_total += collision_cost * 7.5
        penalty_total += airborne_frames * 1.2
        penalty_total += max(0, off_track_frames - 24) * cfg.fall_frame_penalty
        penalty_total += fall_events * cfg.fall_event_penalty
        penalty_total += reset_frames * cfg.reset_frame_penalty
        penalty_total += stall_frames * cfg.stall_frame_penalty
        if min_y < fall_y:
            penalty_total += (fall_y - min_y) * cfg.fall_depth_penalty
        if hard_fail:
            penalty_total += cfg.hard_fail_penalty

        fitness = n_float(
            "fitness",
            progress_reward + checkpoint_reward + speed_reward + stability_reward + finish_reward - penalty_total,
        )

        return CandidateMetrics(
            fitness=fitness,
            max_checkpoint=max_checkpoint,
            track_progress_pct=track_progress_pct,
            first_checkpoint_progress_pct=first_checkpoint_progress_pct,
            distance_to_first_checkpoint=distance_to_first_checkpoint,
            checkpoints_cleared=checkpoints_cleared,
            next_checkpoint_index=next_checkpoint_index,
            checkpoint_leg_progress_pct=checkpoint_leg_progress_pct,
            distance_to_next_checkpoint_pct=distance_to_next_checkpoint_pct,
            finish_frame=finish_frame,
            avg_speed=avg_speed,
            max_speed=max_speed,
            progress_reward=progress_reward,
            speed_reward=speed_reward,
            checkpoint_reward=checkpoint_reward,
            finish_reward=finish_reward,
            stability_reward=stability_reward,
            penalty_total=penalty_total,
            collision_cost=collision_cost,
            airborne_frames=airborne_frames,
            off_track_frames=off_track_frames,
            fall_events=fall_events,
            min_y=min_y,
            reset_frames=reset_frames,
            stall_frames=stall_frames,
            hard_fail=hard_fail,
        )

    def _evaluate_genome_live_for_trainer(
        self,
        *,
        run_id: str,
        track: str,
        genome: list[float],
        cfg: GAConfig,
        stop_event: threading.Event,
    ) -> CandidateMetrics | None:
        if stop_event.is_set():
            return None

        prepared_state = bool(self.real_eval_prepared_by_run.get(run_id, False))
        retry_after_ts = float(self.real_eval_prepare_retry_after_ts_by_run.get(run_id, 0.0))
        if (not prepared_state) and time.time() >= retry_after_ts:
            self.log_events.put(f"{run_id}: preparing map and telemetry listener...")
            prepared = False
            try:
                prepared = self.browser.focus_and_prepare_run(
                    run_id=run_id,
                    track=track,
                    show_instructions=True,
                    focus_window=False,
                    timeout_s=6.0,
                )
            except Exception:
                prepared = False
            self.real_eval_prepared_by_run[run_id] = bool(prepared)
            if prepared:
                self.real_eval_prepare_retry_after_ts_by_run[run_id] = 0.0
            else:
                # Avoid spending ~20s in preflight before every single evaluation.
                self.real_eval_prepare_retry_after_ts_by_run[run_id] = time.time() + 45.0
                self.log_events.put(
                    f"{run_id}: prepare did not confirm active map; continuing with in-eval control recovery."
                )

        result = self.browser.evaluate_genome_live(
            run_id=run_id,
            genome=genome,
            eval_ms=int(max(450, cfg.eval_seconds * 1000.0)),
            time_scale=cfg.time_scale,
            track=track,
            penalties=self._live_penalty_payload(cfg),
            ensure_started=False,
        )
        if result is None and not stop_event.is_set():
            self.log_events.put(f"{run_id}: telemetry timeout, retrying map start and evaluation...")
            prepared_retry = False
            try:
                prepared_retry = self.browser.focus_and_prepare_run(
                    run_id=run_id,
                    track=track,
                    show_instructions=True,
                    focus_window=False,
                )
            except Exception:
                prepared_retry = False
            self.real_eval_prepared_by_run[run_id] = bool(prepared_retry)
            if prepared_retry:
                self.real_eval_prepare_retry_after_ts_by_run[run_id] = 0.0
            else:
                self.real_eval_prepare_retry_after_ts_by_run[run_id] = time.time() + 30.0
                self.log_events.put(f"{run_id}: retry prepare still could not confirm active map.")
            result = self.browser.evaluate_genome_live(
                run_id=run_id,
                genome=genome,
                eval_ms=int(max(450, cfg.eval_seconds * 1000.0)),
                time_scale=cfg.time_scale,
                track=track,
                penalties=self._live_penalty_payload(cfg),
                ensure_started=False,
            )
        if result is None:
            self.real_eval_prepared_by_run[run_id] = False
            self.real_eval_prepare_retry_after_ts_by_run[run_id] = time.time() + 20.0
            self._log_error_event(
                "live_eval_failed",
                f"{run_id}: live evaluation returned no result after retry",
                {
                    "track": track,
                    "eval_seconds": float(cfg.eval_seconds),
                    "time_scale": float(cfg.time_scale),
                },
            )
            return None
        if bool(result.get("controlReady", False)):
            self.real_eval_prepared_by_run[run_id] = True
            self.real_eval_prepare_retry_after_ts_by_run[run_id] = 0.0
        return self._live_result_to_metrics(result=result, cfg=cfg, track=track)

    def start_training(self) -> None:
        if self.trainer_thread is not None and self.trainer_thread.is_alive():
            self.log("Trainer is already running")
            return

        cfg = self._collect_ga_config()
        if cfg is None:
            return

        track = ProgressStore.sanitize_track(self.track_var.get())
        self.track_var.set(track)
        self.progress_track_var.set(f"progress/{track}")

        live_evaluator: Callable[[list[float], GAConfig, threading.Event], CandidateMetrics | None] | None = None
        live_evaluator_pool: list[
            Callable[[list[float], GAConfig, threading.Event], CandidateMetrics | None]
        ] = []
        self.real_eval_run_id = None
        self.real_eval_run_ids = []
        self.real_eval_prepared_by_run.clear()
        self.real_eval_prepare_retry_after_ts_by_run.clear()
        if cfg.real_mode:
            run_ids = self._ensure_real_eval_runs(track=track)
            if not run_ids:
                self._log_error_event(
                    "start_training_blocked",
                    "Real mode unavailable: no Selenium-backed run ready",
                    {"track": track},
                )
                self.log(
                    "Real telemetry preflight failed. Falling back to synthetic GA so training can continue."
                )
                cfg = GAConfig(
                    population=cfg.population,
                    generations=cfg.generations,
                    endless_mode=cfg.endless_mode,
                    real_mode=False,
                    eval_seconds=cfg.eval_seconds,
                    time_scale=cfg.time_scale,
                    mutation_rate=cfg.mutation_rate,
                    mutation_sigma=cfg.mutation_sigma,
                    elites=cfg.elites,
                    fall_event_penalty=cfg.fall_event_penalty,
                    fall_frame_penalty=cfg.fall_frame_penalty,
                    fall_depth_penalty=cfg.fall_depth_penalty,
                    reset_frame_penalty=cfg.reset_frame_penalty,
                    stall_frame_penalty=cfg.stall_frame_penalty,
                    hard_fail_penalty=cfg.hard_fail_penalty,
                ).normalized()
                self.ga_real_mode_var.set(False)
                self._log_error_event(
                    "start_training_real_fallback",
                    "Fell back to synthetic mode after real preflight failure",
                    {"track": track},
                )
            else:
                max_effective_workers = max(1, self._recommended_parallel_eval_limit())
                if len(run_ids) > max_effective_workers:
                    self.log(
                        f"Using {max_effective_workers}/{len(run_ids)} run windows for live evaluation "
                        f"to match hardware limits."
                    )
                    run_ids = run_ids[:max_effective_workers]
                tuned_cfg = self._scale_config_for_hardware(cfg=cfg, worker_windows=len(run_ids))
                if tuned_cfg != cfg:
                    cfg = tuned_cfg
                    self.ga_population_var.set(cfg.population)
                    self.ga_eval_seconds_var.set(cfg.eval_seconds)
                    self.ga_time_scale_var.set(cfg.time_scale)
                    self.ga_mutation_rate_var.set(cfg.mutation_rate)
                    self.ga_mutation_sigma_var.set(cfg.mutation_sigma)
                    self.ga_elites_var.set(cfg.elites)
                    self.log(
                        "Runtime hardware scaling applied: "
                        f"workers={len(run_ids)}, population={cfg.population}, elites={cfg.elites}, "
                        f"eval_seconds={cfg.eval_seconds:.1f}, time_scale={cfg.time_scale:.1f}, "
                        f"mutation_rate={cfg.mutation_rate:.3f}, mutation_sigma={cfg.mutation_sigma:.3f}"
                    )
                self.real_eval_run_id = run_ids[0]
                self.real_eval_run_ids = list(run_ids)

                for run_id in run_ids:

                    def _live_eval(
                        genome: list[float],
                        live_cfg: GAConfig,
                        stop_event: threading.Event,
                        _run_id: str = run_id,
                    ) -> CandidateMetrics | None:
                        return self._evaluate_genome_live_for_trainer(
                            run_id=_run_id,
                            track=track,
                            genome=genome,
                            cfg=live_cfg,
                            stop_event=stop_event,
                        )

                    live_evaluator_pool.append(_live_eval)

                if live_evaluator_pool:
                    live_evaluator = live_evaluator_pool[0]
                if len(live_evaluator_pool) > 1:
                    self.log(
                        f"Real telemetry mode enabled on {self.real_eval_run_id} with "
                        f"{len(live_evaluator_pool)} parallel evaluator windows."
                    )
                else:
                    self.log(
                        f"Real telemetry mode enabled on {self.real_eval_run_id}. "
                        "Training will evaluate in-game via telemetry."
                    )

        self.trainer_stop_event = threading.Event()
        self.trainer_thread = PythonGATrainer(
            track=track,
            config=cfg,
            resume_snapshot=self.resume_snapshot,
            update_queue=self.events,
            log_queue=self.log_events,
            stop_event=self.trainer_stop_event,
            live_evaluator=live_evaluator,
            live_evaluator_pool=live_evaluator_pool,
        )

        self.resume_snapshot = None
        self.trainer_thread.start()
        self.trainer_state_var.set("Trainer: running (endless)" if cfg.endless_mode else "Trainer: running")
        self.start_train_btn.configure(state=tk.DISABLED)
        self.stop_train_btn.configure(state=tk.NORMAL)
        self.log(f"Started Python GA trainer ({'real telemetry' if cfg.real_mode else 'synthetic'})")

    def stop_training(self) -> None:
        if self.trainer_thread is None or not self.trainer_thread.is_alive():
            self.log("Trainer is not running")
            return
        self.trainer_stop_event.set()
        self.real_eval_prepared_by_run.clear()
        self.real_eval_prepare_retry_after_ts_by_run.clear()
        self.log("Stop requested for trainer")

    def _ensure_at_least_one_run_window(self) -> bool:
        if self.browser.running_count() > 0 and self.browser.runs and self.browser.has_visible_run():
            return True

        launch = self._collect_launch()
        if launch is None:
            return False
        track, _runs, browser = launch

        base = self.server.start()
        self.server_var.set("Server: running")
        self.base_url_var.set(f"Base URL: {base}")

        if self.browser.running_count() > 0 and self.browser.runs and not self.browser.has_visible_run():
            self.log("All active instances are headless. Relaunching one visible main window for playback.")

        launched = self.browser.launch_runs(
            base_url=base,
            browser_choice=browser,
            track=track,
            run_count=1,
            auto_start_track=bool(self.auto_start_map_var.get()),
            headless_workers=False,
        )
        self.instances_live_var.set(f"Run instances alive: {self.browser.running_count()}")
        if not launched:
            self.log("Could not launch a main run window.")
            return False
        self.log("Launched one main run window.")
        self._refresh_instance_progress_panel()
        return True

    def _export_best_replay_payload(
        self,
        *,
        track: str,
        genome: list[float],
        time_scale: float,
        penalties: dict[str, float],
    ) -> str | None:
        safe_track = ProgressStore.sanitize_track(track)
        track_dir = os.path.join(self.project_dir, "progress", safe_track)
        os.makedirs(track_dir, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        latest_path = os.path.join(track_dir, "best_replay_latest.json")
        archive_path = os.path.join(track_dir, f"best_replay_{stamp}.json")

        best_payload: dict[str, object] | None = None
        if self.global_best is not None:
            best_payload = {
                "fitness": float(self.global_best.metrics.fitness),
                "max_checkpoint": int(self.global_best.metrics.max_checkpoint),
                "track_progress_pct": float(self.global_best.metrics.track_progress_pct),
                "finish_frame": self.global_best.metrics.finish_frame,
                "avg_speed": float(self.global_best.metrics.avg_speed),
                "max_speed": float(self.global_best.metrics.max_speed),
                "fall_events": int(self.global_best.metrics.fall_events),
                "hard_fail": bool(self.global_best.metrics.hard_fail),
            }

        payload = {
            "app": "polytrack-python-control",
            "kind": "best-replay",
            "saved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "track": safe_track,
            "time_scale": float(max(1.0, time_scale)),
            "penalties": {k: float(v) for k, v in penalties.items()},
            "genome": [float(v) for v in genome],
            "best_metrics": best_payload,
        }
        try:
            with open(latest_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
            with open(archive_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
        except Exception as err:
            self.log(f"Failed to export best replay payload: {err}")
            return None

        return latest_path

    def pause_and_show_best(self) -> None:
        track = ProgressStore.sanitize_track(self.track_var.get())
        time_scale = max(1.0, float(self.ga_time_scale_var.get()))
        penalties = self._current_live_penalties()
        best_genome = self.global_best.genome if (self.global_best is not None and self.global_best.genome) else None
        if best_genome is None:
            self.log("No best genome is available yet for live replay.")
            return

        export_path = self._export_best_replay_payload(
            track=track,
            genome=list(best_genome),
            time_scale=time_scale,
            penalties=penalties,
        )

        if self.trainer_thread is not None and self.trainer_thread.is_alive():
            self.trainer_stop_event.set()
            self.trainer_state_var.set("Trainer: pausing")
            self.log("Pause requested. Trainer is stopping.")
            join_timeout_s = 8.0
            try:
                join_timeout_s = max(3.0, min(30.0, float(self.ga_eval_seconds_var.get()) + 5.0))
            except Exception:
                join_timeout_s = 8.0
            try:
                self.trainer_thread.join(timeout=join_timeout_s)
            except Exception:
                pass
            if self.trainer_thread is not None and self.trainer_thread.is_alive():
                if export_path:
                    self.log(
                        f"Trainer is still shutting down; replay will not start yet. "
                        f"Exported best replay payload to {export_path}"
                    )
                else:
                    self.log("Trainer is still shutting down; replay will not start yet. Try again in a few seconds.")
                return
        else:
            self.log("Trainer is already paused.")

        if not self._ensure_at_least_one_run_window():
            return

        candidate_runs: list[str] = []
        for run_id in self._pick_real_eval_run_ids():
            run = self.browser.runs.get(run_id)
            if run is None or run.headless:
                continue
            if run_id not in self.browser.selenium_drivers:
                continue
            candidate_runs.append(run_id)

        for candidate in [self.browser.pick_focus_run_id(), self.browser.pick_main_run_id(), self.real_eval_run_id]:
            run = self.browser.runs.get(candidate) if candidate else None
            if (
                candidate
                and candidate not in candidate_runs
                and run is not None
                and not run.headless
                and candidate in self.browser.selenium_drivers
            ):
                candidate_runs.append(candidate)

        if not candidate_runs:
            recovered = self._recover_real_eval_run(track=track)
            if recovered:
                run = self.browser.runs.get(recovered)
                if run is not None and not run.headless and recovered in self.browser.selenium_drivers:
                    candidate_runs.append(recovered)
        if not candidate_runs:
            if export_path:
                self.log(
                    f"No Selenium-backed visible run is available for replay. "
                    f"Exported best replay payload to {export_path}"
                )
            else:
                self.log("No Selenium-backed visible run is available for replay.")
            return

        for run_id in candidate_runs:
            prepared = False
            try:
                prepared = self.browser.focus_and_prepare_run(
                    run_id=run_id,
                    track=track,
                    show_instructions=True,
                    focus_window=False,
                )
            except Exception:
                prepared = False
            if prepared:
                self.log(f"Replay target prepared on {run_id} (track={track}).")
            else:
                self.log(f"{run_id}: prepare not confirmed; attempting live best replay anyway.")

            started = False
            try:
                started = self.browser.start_live_best_playback(
                    run_id=run_id,
                    genome=best_genome,
                    track=track,
                    time_scale=time_scale,
                    penalties=penalties,
                )
            except Exception:
                started = False
            if started:
                if export_path:
                    self.log(f"Live best policy replay started on {run_id}. Replay payload: {export_path}")
                else:
                    self.log(f"Live best policy replay started on {run_id}.")
                return

        if export_path:
            self.log(f"Could not start live best replay on available runs. Exported best replay payload to {export_path}")
        else:
            self.log("Could not start live best replay on available runs.")

    def show_live_game_window(self) -> None:
        run_id = self.browser.pick_main_run_id()
        if run_id is None:
            self.log("No run window available to show.")
            return
        run = self.browser.runs.get(run_id)
        if run is None:
            self.log(f"{run_id}: run metadata is unavailable.")
            return

        driver = self.browser.selenium_drivers.get(run_id)
        if driver is not None:
            try:
                if run.window_handle:
                    driver.switch_to.window(run.window_handle)
                driver.execute_script("window.focus();")
                self.log(f"Showing live game window: {run_id} ({run.url})")
                return
            except Exception as err:
                self.log(f"{run_id}: could not focus Selenium window directly ({err}).")

        try:
            webbrowser.open(run.url, new=1)
            self.log(f"Opened live game URL for {run_id}: {run.url}")
        except Exception as err:
            self.log(f"Could not open live game URL for {run_id}: {err}")

    def reset_history(self) -> None:
        self.history = {
            "fitness": [],
            "checkpoint": [],
            "finish_time": [],
            "evals": [],
            "avg_speed": [],
        }
        self.history_counter = 0
        self.last_metrics = None
        self.global_best = None
        self.latest_snapshot = None
        self.resume_snapshot = None
        self.real_eval_run_id = None
        self.real_eval_run_ids = []
        self.real_eval_prepared_by_run.clear()
        self.real_eval_prepare_retry_after_ts_by_run.clear()

        self.gen_var.set("-")
        self.candidate_var.set("-")
        self.best_fitness_var.set("-")
        self.best_checkpoint_var.set("-")
        self.best_finish_var.set("-")
        self.best_finish_time_var.set("-")
        self.eta_var.set("-")
        self.race_completion_eta_var.set("-")
        self.evals_min_var.set("0.00")
        self.track_progress_var.set("-")
        self.next_checkpoint_var.set("-")
        self.completed_checkpoints_var.set("-")
        self.first_cp_progress_var.set("-")
        self.first_cp_distance_var.set("-")
        self.first_cp_reached_var.set("-")
        self.progress_summary_var.set("Waiting for training data.")
        self.live_game_status_var.set("No live game window yet.")
        self.track_progress_bar_var.set(0.0)
        self.leg_progress_bar_var.set(0.0)
        self.completion_confidence_bar_var.set(0.0)
        self.avg_speed_var.set("-")
        self.falls_var.set("-")
        self.min_y_var.set("-")

        self.best_genome_text.delete("1.0", tk.END)
        self.best_genome_text.insert("1.0", "(no genome yet)")
        self._draw_all_graphs()
        self.log("Reset in-memory training history")

    @staticmethod
    def _format_duration(seconds: float | None) -> str:
        if seconds is None:
            return "-"
        total = max(0, int(round(seconds)))
        hours = total // 3600
        minutes = (total % 3600) // 60
        secs = total % 60
        if hours > 0:
            return f"{hours}h {minutes}m {secs}s"
        if minutes > 0:
            return f"{minutes}m {secs}s"
        return f"{secs}s"

    @staticmethod
    def _format_eta(*, eta_seconds: float | None, remaining_evals: int | None, endless_mode: bool) -> str:
        if endless_mode:
            return "Endless mode"
        base = ControlCenterGUI._format_duration(eta_seconds)
        if base == "-":
            return "-"
        if remaining_evals is not None:
            return f"{base} ({remaining_evals} evals left)"
        return base

    def _predict_race_completion_eta_seconds(self, update: TrainerUpdate) -> float | None:
        if self.global_best is not None and self.global_best.metrics.finish_frame is not None:
            return 0.0
        if update.evals_per_min <= 0.001:
            return None

        points = self.history.get("checkpoint", [])
        if len(points) < 10:
            return None

        recent = points[-120:]
        n = len(recent)
        sx = sum(float(x) for x, _ in recent)
        sy = sum(float(y) for _, y in recent)
        sxx = sum(float(x) * float(x) for x, _ in recent)
        sxy = sum(float(x) * float(y) for x, y in recent)
        denom = n * sxx - sx * sx
        if abs(denom) < 1e-9:
            return None

        slope = (n * sxy - sx * sy) / denom
        if slope <= 0.001:
            return None

        current_cp = float(recent[-1][1])
        target_cp = 118.0
        remaining_cp = max(0.0, target_cp - current_cp)
        if remaining_cp <= 0.0:
            return 0.0

        evals_needed = remaining_cp / slope
        eta_s = (evals_needed / update.evals_per_min) * 60.0

        metrics = update.latest_metrics or (update.best.metrics if update.best is not None else None)
        if metrics is not None:
            risk_scale = 1.0 + min(0.9, metrics.fall_events * 0.08 + max(0.0, -metrics.min_y - 2.0) * 0.05)
            eta_s *= risk_scale
        return eta_s

    def _consume_update(self, update: TrainerUpdate) -> None:
        if update.latest_metrics is not None:
            self.last_metrics = update.latest_metrics

        if update.best is not None:
            self.global_best = update.best
            self.best_fitness_var.set(f"{update.best.metrics.fitness:.2f}")
            self.best_checkpoint_var.set(str(update.best.metrics.max_checkpoint))
            if update.best.metrics.finish_frame is None:
                self.best_finish_var.set("-")
                self.best_finish_time_var.set("-")
            else:
                self.best_finish_var.set(str(update.best.metrics.finish_frame))
                self.best_finish_time_var.set(f"{update.best.metrics.finish_frame / 60.0:.2f}")

            self.best_genome_text.delete("1.0", tk.END)
            payload = {
                "fitness": round(update.best.metrics.fitness, 4),
                "max_checkpoint": update.best.metrics.max_checkpoint,
                "track_progress_pct": round(update.best.metrics.track_progress_pct, 4),
                "first_checkpoint_progress_pct": round(update.best.metrics.first_checkpoint_progress_pct, 4),
                "distance_to_first_checkpoint": round(update.best.metrics.distance_to_first_checkpoint, 6),
                "checkpoints_cleared": update.best.metrics.checkpoints_cleared,
                "next_checkpoint_index": update.best.metrics.next_checkpoint_index,
                "checkpoint_leg_progress_pct": round(update.best.metrics.checkpoint_leg_progress_pct, 4),
                "distance_to_next_checkpoint_pct": round(update.best.metrics.distance_to_next_checkpoint_pct, 4),
                "finish_frame": update.best.metrics.finish_frame,
                "avg_speed": round(update.best.metrics.avg_speed, 4),
                "max_speed": round(update.best.metrics.max_speed, 4),
                "progress_reward": round(update.best.metrics.progress_reward, 4),
                "checkpoint_reward": round(update.best.metrics.checkpoint_reward, 4),
                "speed_reward": round(update.best.metrics.speed_reward, 4),
                "finish_reward": round(update.best.metrics.finish_reward, 4),
                "stability_reward": round(update.best.metrics.stability_reward, 4),
                "penalty_total": round(update.best.metrics.penalty_total, 4),
                "collision_cost": round(update.best.metrics.collision_cost, 4),
                "airborne_frames": update.best.metrics.airborne_frames,
                "off_track_frames": update.best.metrics.off_track_frames,
                "fall_events": update.best.metrics.fall_events,
                "min_y": round(update.best.metrics.min_y, 4),
                "reset_frames": update.best.metrics.reset_frames,
                "stall_frames": update.best.metrics.stall_frames,
                "hard_fail": update.best.metrics.hard_fail,
                "genome": [round(v, 6) for v in update.best.genome],
            }
            self.best_genome_text.insert("1.0", json.dumps(payload, indent=2))

        if update.latest_metrics is not None:
            m = update.latest_metrics
            self.avg_speed_var.set(f"{m.avg_speed:.2f}")
            self.falls_var.set(str(m.fall_events))
            self.min_y_var.set(f"{m.min_y:.2f}")
            self.track_progress_var.set(f"{m.track_progress_pct:.1f}%")
            self.next_checkpoint_var.set(str(m.next_checkpoint_index))
            self.completed_checkpoints_var.set(str(m.checkpoints_cleared))
            self.first_cp_progress_var.set(f"{m.checkpoint_leg_progress_pct:.1f}%")
            self.first_cp_distance_var.set(f"{m.distance_to_next_checkpoint_pct:.1f}%")
            self.first_cp_reached_var.set("Yes" if m.distance_to_next_checkpoint_pct <= 0.001 else "No")
            self.track_progress_bar_var.set(max(0.0, min(100.0, m.track_progress_pct)))
            self.leg_progress_bar_var.set(max(0.0, min(100.0, m.checkpoint_leg_progress_pct)))

            completion_confidence = (
                m.track_progress_pct * 0.62
                + m.checkpoint_leg_progress_pct * 0.24
                + min(20.0, m.avg_speed / 9.5)
                - m.fall_events * 2.8
                - max(0.0, -m.min_y - 1.8) * 2.2
            )
            completion_confidence = max(0.0, min(100.0, completion_confidence))
            self.completion_confidence_bar_var.set(completion_confidence)

            self.progress_summary_var.set(
                f"CP {m.max_checkpoint}/120 | cleared {m.checkpoints_cleared}/10 | "
                f"next CP {m.next_checkpoint_index} in {m.distance_to_next_checkpoint_pct:.1f}% | "
                f"speed {m.avg_speed:.1f} | falls {m.fall_events}"
            )

        self.gen_var.set(f"{update.generation} / {'∞' if update.endless_mode else update.generations}")
        if update.candidate > 0:
            self.candidate_var.set(f"{update.candidate} / {update.population}")
        else:
            self.candidate_var.set("-")

        self.eta_var.set(
            self._format_eta(
                eta_seconds=update.eta_seconds,
                remaining_evals=update.remaining_evals,
                endless_mode=update.endless_mode,
            )
        )
        self.evals_min_var.set(f"{update.evals_per_min:.2f}")

        if update.snapshot is not None:
            self.latest_snapshot = update.snapshot

        if update.best is not None:
            self._append_history("fitness", update.best.metrics.fitness, index=update.eval_count)
            self._append_history("checkpoint", float(update.best.metrics.max_checkpoint), index=update.eval_count)
        self._append_history("evals", update.evals_per_min, index=update.eval_count)
        if update.latest_metrics is not None:
            self._append_history("avg_speed", update.latest_metrics.avg_speed, index=update.eval_count)
        if (
            update.kind == "generation"
            and update.latest_metrics is not None
            and update.latest_metrics.finish_frame is not None
        ):
            self._append_history(
                "finish_time",
                update.latest_metrics.finish_frame / 60.0,
                index=update.generation,
            )

        race_eta_seconds = self._predict_race_completion_eta_seconds(update)
        if self.global_best is not None and self.global_best.metrics.finish_frame is not None:
            self.race_completion_eta_var.set("Complete (already solved)")
        elif race_eta_seconds is None:
            self.race_completion_eta_var.set("No stable trend yet")
        else:
            self.race_completion_eta_var.set(f"~{self._format_duration(race_eta_seconds)}")

        main_run_id = self.browser.pick_main_run_id()
        if main_run_id is None:
            self.live_game_status_var.set("No live game window yet.")
        else:
            main_run = self.browser.runs.get(main_run_id)
            if main_run is None:
                self.live_game_status_var.set(f"{main_run_id}: unavailable")
            else:
                self.live_game_status_var.set(
                    f"Live game {main_run_id}: {main_run.status} | {main_run.detail}"
                )

        should_draw_graphs = (
            update.kind in {"generation", "finished", "error"}
            or update.best is not None
            or (time.time() - float(self._last_graph_draw_ts)) >= 0.75
        )
        if should_draw_graphs:
            self._draw_all_graphs()
            self._last_graph_draw_ts = time.time()

        if update.kind == "finished":
            self.trainer_state_var.set("Trainer: idle")
            self.start_train_btn.configure(state=tk.NORMAL)
            self.stop_train_btn.configure(state=tk.DISABLED)
            self.real_eval_prepared_by_run.clear()
            self.real_eval_prepare_retry_after_ts_by_run.clear()
            if update.endless_mode:
                self.eta_var.set("Endless mode")
            elif update.eta_seconds is not None:
                self.eta_var.set(self._format_eta(eta_seconds=update.eta_seconds, remaining_evals=0, endless_mode=False))
            if update.snapshot is not None:
                self.resume_snapshot = update.snapshot
            if update.message:
                self.log(update.message)

        elif update.kind == "error":
            self.trainer_state_var.set("Trainer: error")
            self.start_train_btn.configure(state=tk.NORMAL)
            self.stop_train_btn.configure(state=tk.DISABLED)
            self.real_eval_prepared_by_run.clear()
            self.real_eval_prepare_retry_after_ts_by_run.clear()
            self.log(f"Trainer error: {update.message}")

    def _append_history(self, bucket: str, value: float, *, index: int | None = None) -> None:
        if not math.isfinite(value):
            return
        if index is None:
            self.history_counter += 1
            used_index = self.history_counter
        else:
            used_index = max(1, int(index))
            self.history_counter = max(self.history_counter, used_index)
        series = self.history[bucket]
        if series and series[-1][0] == used_index:
            series[-1] = (used_index, value)
        else:
            series.append((used_index, value))
        history_limit = self._history_limit()
        if len(series) > history_limit:
            del series[: len(series) - history_limit]

    def _history_limit(self) -> int:
        _cores, ram_gb, _apple_silicon = self._hardware_profile()
        if ram_gb <= 8.8:
            return min(self.HISTORY_MAX, 260)
        if ram_gb <= 12.5:
            return min(self.HISTORY_MAX, 320)
        return self.HISTORY_MAX

    # ---------- graphs ----------

    @staticmethod
    def _resample_polyline(points: list[tuple[float, float]], samples: int) -> list[tuple[float, float]]:
        if not points:
            return []
        if len(points) == 1:
            return [points[0] for _ in range(max(1, samples))]
        count = max(2, int(samples))

        seg_lengths: list[float] = []
        total_len = 0.0
        for i in range(len(points) - 1):
            dx = float(points[i + 1][0]) - float(points[i][0])
            dy = float(points[i + 1][1]) - float(points[i][1])
            seg = math.hypot(dx, dy)
            seg_lengths.append(seg)
            total_len += seg
        if total_len <= 1e-9:
            return [points[0] for _ in range(count)]

        out: list[tuple[float, float]] = []
        step = total_len / float(count - 1)
        seg_idx = 0
        seg_start_dist = 0.0
        for sample_idx in range(count):
            target_dist = min(total_len, sample_idx * step)
            while (
                seg_idx < len(seg_lengths) - 1
                and seg_start_dist + seg_lengths[seg_idx] < target_dist
            ):
                seg_start_dist += seg_lengths[seg_idx]
                seg_idx += 1
            seg_len = max(1e-9, seg_lengths[seg_idx])
            t = (target_dist - seg_start_dist) / seg_len
            ax, ay = points[seg_idx]
            bx, by = points[seg_idx + 1]
            out.append((float(ax) + (float(bx) - float(ax)) * t, float(ay) + (float(by) - float(ay)) * t))
        return out

    def _draw_summer1_overlay(self) -> None:
        if not hasattr(self, "canvas_summer1_overlay"):
            return

        canvas = self.canvas_summer1_overlay
        width = max(640, canvas.winfo_width() or int(canvas["width"]))
        height = max(220, canvas.winfo_height() or int(canvas["height"]))
        canvas.delete("all")
        canvas.configure(background="#081015")

        left = 24
        right = 24
        top = 26
        bottom = 22
        plot_w = width - left - right
        plot_h = height - top - bottom

        for gx in range(6):
            x = left + (plot_w * gx / 5.0)
            canvas.create_line(x, top, x, top + plot_h, fill="#102330")
        for gy in range(5):
            y = top + (plot_h * gy / 4.0)
            canvas.create_line(left, y, left + plot_w, y, fill="#102330")

        points = self.summer1_overlay_points
        if not points or len(points) < 2:
            canvas.create_text(20, 20, text="Overlay unavailable", fill="#8fb6c7", anchor="nw")
            return

        def xy(point: tuple[float, float]) -> tuple[float, float]:
            return (
                left + float(point[0]) * plot_w,
                top + (1.0 - float(point[1])) * plot_h,
            )

        base_coords: list[float] = []
        for pt in points:
            px, py = xy(pt)
            base_coords.extend([px, py])

        canvas.create_line(
            *base_coords,
            fill="#1b3240",
            width=16,
            smooth=True,
            capstyle=tk.ROUND,
            joinstyle=tk.ROUND,
        )
        canvas.create_line(
            *base_coords,
            fill="#355d6a",
            width=6,
            smooth=True,
            capstyle=tk.ROUND,
            joinstyle=tk.ROUND,
        )

        cp_major = [0, 24, 48, 72, 96, 120]
        span = max(1, len(points) - 2)
        for cp in cp_major:
            idx = min(span, max(0, int(round((cp / 120.0) * span))))
            px, py = xy(points[idx])
            canvas.create_oval(px - 2, py - 2, px + 2, py + 2, fill="#5f8ea1", outline="")

        best_checkpoint = 0
        best_progress_pct = 0.0
        best_time_label = "time: -"
        if self.global_best is not None:
            m = self.global_best.metrics
            best_checkpoint = max(0, min(120, int(m.max_checkpoint)))
            best_progress_pct = max(0.0, min(100.0, float(m.track_progress_pct)))
            if m.finish_frame is not None:
                best_time_label = f"time: {m.finish_frame / 60.0:.2f}s finish"
            elif m.avg_speed > 0.001 and best_progress_pct > 0.0:
                distance_units = 1200.0 * (best_progress_pct / 100.0)
                elapsed_s = distance_units / max(1.0, float(m.avg_speed))
                best_time_label = f"time: {elapsed_s:.2f}s to current best distance"
        else:
            cp_hist = self.history.get("checkpoint", [])
            if cp_hist:
                try:
                    best_checkpoint = max(0, min(120, int(round(cp_hist[-1][1]))))
                    best_progress_pct = (best_checkpoint / 120.0) * 100.0
                except Exception:
                    best_checkpoint = 0
                    best_progress_pct = 0.0

        progress_ratio = max(0.0, min(1.0, best_checkpoint / 120.0))
        progress_idx = min(span, max(0, int(round(progress_ratio * span))))
        if progress_idx > 0:
            run_coords: list[float] = []
            for pt in points[: progress_idx + 1]:
                px, py = xy(pt)
                run_coords.extend([px, py])
            canvas.create_line(
                *run_coords,
                fill="#74efff",
                width=7,
                smooth=True,
                capstyle=tk.ROUND,
                joinstyle=tk.ROUND,
            )
            ex, ey = xy(points[progress_idx])
            canvas.create_oval(ex - 5, ey - 5, ex + 5, ey + 5, fill="#74efff", outline="#dffcff")
            canvas.create_text(
                min(width - 10, ex + 10),
                max(14, ey - 12),
                text=best_time_label,
                fill="#b5f6ff",
                anchor="sw",
                font=("Menlo", 9, "bold"),
            )

        sx, sy = xy(points[0])
        fx, fy = xy(points[span])
        canvas.create_oval(sx - 6, sy - 6, sx + 6, sy + 6, fill="#7ee6a6", outline="#d7ffe7")
        canvas.create_text(sx + 10, sy - 10, text="START", fill="#aaf7c4", anchor="sw", font=("Menlo", 9, "bold"))
        canvas.create_oval(fx - 6, fy - 6, fx + 6, fy + 6, fill="#ffb58e", outline="#ffe1d4")
        canvas.create_text(fx + 10, fy + 12, text="FINISH", fill="#ffd8c2", anchor="nw", font=("Menlo", 9, "bold"))

        canvas.create_text(
            left,
            8,
            text=f"Summer1 overlay  |  best distance: CP {best_checkpoint}/120 ({best_progress_pct:.1f}%)  |  {best_time_label}",
            fill="#9ec0cd",
            anchor="nw",
            font=("Helvetica", 10, "bold"),
        )

    def _draw_all_graphs(self) -> None:
        self._draw_summer1_overlay()
        self._draw_chart(
            self.canvas_fitness,
            title="Best Fitness",
            series=[("fitness", "#7fd8ff")],
        )
        self._draw_chart(
            self.canvas_checkpoint,
            title="Best Checkpoint",
            series=[("checkpoint", "#9af4c3")],
        )
        self._draw_chart(
            self.canvas_finish,
            title="Best Finish Time Per Generation (seconds)",
            series=[("finish_time", "#ffc78f")],
        )
        self._draw_chart(
            self.canvas_pace,
            title="Evals/Min + Avg Speed",
            series=[("evals", "#ffd07a"), ("avg_speed", "#d0b5ff")],
        )

    @staticmethod
    def _edge_zoom_ratio(ratio: float, gamma: float = 0.55) -> float:
        r = max(0.0, min(1.0, float(ratio)))
        g = max(0.2, min(1.0, float(gamma)))
        if g >= 0.999:
            return r
        if r <= 0.5:
            return 0.5 * ((r / 0.5) ** g)
        return 1.0 - 0.5 * (((1.0 - r) / 0.5) ** g)

    def _draw_chart(self, canvas: tk.Canvas, *, title: str, series: list[tuple[str, str]]) -> None:
        width = max(640, canvas.winfo_width() or int(canvas["width"]))
        height = max(180, canvas.winfo_height() or int(canvas["height"]))

        canvas.delete("all")
        canvas.configure(background="#0f1c24")

        left = 52
        right = 14
        top = 14
        bottom = 24

        plot_w = width - left - right
        plot_h = height - top - bottom

        canvas.create_text(10, 10, text=title, fill="#9ec0cd", anchor="nw", font=("Helvetica", 10, "bold"))

        for i in range(5):
            y = top + (plot_h * i / 4)
            canvas.create_line(left, y, width - right, y, fill="#2f4a57")

        all_points: list[float] = []
        all_indices: list[int] = []
        for key, _ in series:
            data = self.history.get(key, [])
            for idx, value in data:
                all_indices.append(int(idx))
                all_points.append(value)

        if not all_points:
            canvas.create_text(left + 10, top + 20, text="No data yet", fill="#9db9c6", anchor="nw")
            return

        min_v = min(all_points)
        max_v = max(all_points)
        if min_v == max_v:
            min_v -= 1.0
            max_v += 1.0

        def y_pos(v: float) -> float:
            ratio = (v - min_v) / (max_v - min_v)
            return top + (1.0 - ratio) * plot_h

        min_idx = min(all_indices) if all_indices else 1
        max_idx = max(all_indices) if all_indices else 1
        idx_span = max(1, max_idx - min_idx)

        def x_pos(idx: int) -> float:
            ratio = (idx - min_idx) / idx_span
            zoomed = self._edge_zoom_ratio(ratio)
            return left + (zoomed * plot_w)

        for key, color in series:
            data = self.history.get(key, [])
            if len(data) < 2:
                if len(data) == 1:
                    x = x_pos(int(data[0][0]))
                    y = y_pos(data[0][1])
                    canvas.create_oval(x - 2, y - 2, x + 2, y + 2, fill=color, outline=color)
                continue

            coords: list[float] = []
            for raw_idx, value in data:
                x = x_pos(int(raw_idx))
                y = y_pos(value)
                coords.extend([x, y])
            canvas.create_line(*coords, fill=color, width=2.0, smooth=True)

        canvas.create_text(6, top + 6, text=f"{max_v:.2f}", fill="#9ec0cd", anchor="nw", font=("Menlo", 9))
        canvas.create_text(
            6,
            top + plot_h - 10,
            text=f"{min_v:.2f}",
            fill="#9ec0cd",
            anchor="nw",
            font=("Menlo", 9),
        )

        legend_x = width - right - 100
        legend_y = top + 8
        for idx, (key, color) in enumerate(series):
            y = legend_y + idx * 14
            canvas.create_line(legend_x, y, legend_x + 16, y, fill=color, width=2)
            canvas.create_text(legend_x + 20, y, text=key, fill="#dcecf4", anchor="w", font=("Menlo", 9))

        canvas.create_text(
            left,
            height - 6,
            text=f"{min_idx}",
            fill="#9ec0cd",
            anchor="sw",
            font=("Menlo", 9),
        )
        canvas.create_text(
            width - right,
            height - 6,
            text=f"{max_idx}  (edge zoom)",
            fill="#9ec0cd",
            anchor="se",
            font=("Menlo", 9),
        )

    # ---------- progress ----------

    def _snapshot_payload(self) -> dict[str, object]:
        launch = {
            "track": ProgressStore.sanitize_track(self.track_var.get()),
            "instances": int(self.instances_var.get()),
            "browser": self.browser_var.get().strip() or "auto",
            "auto_start_map": bool(self.auto_start_map_var.get()),
            "headless_workers": bool(self.headless_workers_var.get()),
        }

        ga_cfg = asdict(self._collect_ga_config() or GAConfig())

        history_payload = {
            key: [{"i": i, "v": v} for i, v in values]
            for key, values in self.history.items()
        }

        best_payload: dict[str, object] | None = None
        if self.global_best is not None:
            best_payload = {
                "genome": [round(v, 6) for v in self.global_best.genome],
                "fitness": round(self.global_best.metrics.fitness, 4),
                "max_checkpoint": self.global_best.metrics.max_checkpoint,
                "track_progress_pct": round(self.global_best.metrics.track_progress_pct, 4),
                "first_checkpoint_progress_pct": round(self.global_best.metrics.first_checkpoint_progress_pct, 4),
                "distance_to_first_checkpoint": round(self.global_best.metrics.distance_to_first_checkpoint, 6),
                "checkpoints_cleared": self.global_best.metrics.checkpoints_cleared,
                "next_checkpoint_index": self.global_best.metrics.next_checkpoint_index,
                "checkpoint_leg_progress_pct": round(self.global_best.metrics.checkpoint_leg_progress_pct, 4),
                "distance_to_next_checkpoint_pct": round(self.global_best.metrics.distance_to_next_checkpoint_pct, 4),
                "finish_frame": self.global_best.metrics.finish_frame,
                "avg_speed": round(self.global_best.metrics.avg_speed, 4),
                "max_speed": round(self.global_best.metrics.max_speed, 4),
                "progress_reward": round(self.global_best.metrics.progress_reward, 4),
                "checkpoint_reward": round(self.global_best.metrics.checkpoint_reward, 4),
                "speed_reward": round(self.global_best.metrics.speed_reward, 4),
                "finish_reward": round(self.global_best.metrics.finish_reward, 4),
                "stability_reward": round(self.global_best.metrics.stability_reward, 4),
                "penalty_total": round(self.global_best.metrics.penalty_total, 4),
                "collision_cost": round(self.global_best.metrics.collision_cost, 4),
                "airborne_frames": self.global_best.metrics.airborne_frames,
                "off_track_frames": self.global_best.metrics.off_track_frames,
                "fall_events": self.global_best.metrics.fall_events,
                "min_y": round(self.global_best.metrics.min_y, 4),
                "reset_frames": self.global_best.metrics.reset_frames,
                "stall_frames": self.global_best.metrics.stall_frames,
                "hard_fail": self.global_best.metrics.hard_fail,
            }

        trainer_snapshot_dict: dict[str, object] | None = None
        if self.latest_snapshot is not None:
            trainer_snapshot_dict = {
                "version": self.latest_snapshot.version,
                "track": self.latest_snapshot.track,
                "config": self.latest_snapshot.config,
                "generation_completed": self.latest_snapshot.generation_completed,
                "eval_count": self.latest_snapshot.eval_count,
                "population": self.latest_snapshot.population,
                "global_best": self.latest_snapshot.global_best,
                "saved_at": self.latest_snapshot.saved_at,
            }

        return {
            "app": "polytrack-python-control",
            "saved_by": "main.py",
            "launch": launch,
            "ga_config": ga_cfg,
            "history": history_payload,
            "best": best_payload,
            "trainer_snapshot": trainer_snapshot_dict,
            "runtime": {
                "server_running": self.server.running,
                "run_windows_alive": self.browser.running_count(),
                "trainer_running": bool(self.trainer_thread and self.trainer_thread.is_alive()),
            },
        }

    def save_snapshot(self) -> None:
        track = ProgressStore.sanitize_track(self.track_var.get())
        label = self.save_label_var.get().strip() or "snapshot"
        payload = self._snapshot_payload()

        try:
            info = self.progress.save(track, label, payload)
        except Exception as err:
            messagebox.showerror("Save failed", str(err))
            return

        self.log(f"Saved snapshot: {info['name']} in progress/{info['track']}")
        self._refresh_snapshot_list(select_name=str(info["name"]))

    def _has_progress_data(self) -> bool:
        if self.latest_snapshot is not None or self.global_best is not None:
            return True
        return any(bool(series) for series in self.history.values())

    def _tick_autosave(self) -> None:
        try:
            if not bool(self.autosave_enabled_var.get()):
                self.autosave_status_var.set("Autosave: disabled")
            elif not self._has_progress_data():
                self.autosave_status_var.set("Autosave: waiting for data")
            else:
                track = ProgressStore.sanitize_track(self.track_var.get())
                payload = self._snapshot_payload()
                max_count = max(1, min(200, int(self.autosave_max_count_var.get())))
                self.autosave_max_count_var.set(max_count)

                info = self.progress.save_autosave(track, payload, max_count=max_count)
                self.autosave_status_var.set(
                    f"Autosave: wrote {info['name']} (max {max_count}, oldest auto-deleted)"
                )
                self.autosave_last_var.set(str(info["saved_at"]))
                self.log(f"Autosaved progress/{info['track']} -> autosaves/{info['track']}/{info['name']}")
        except Exception as err:
            self.autosave_status_var.set("Autosave: error")
            self.log(f"Autosave failed: {err}")
        finally:
            try:
                self.root.after(5 * 60 * 1000, self._tick_autosave)
            except Exception:
                pass

    def _selected_snapshot_name(self) -> str | None:
        selection = self.snapshot_listbox.curselection()
        if not selection:
            return None
        index = selection[0]
        line = self.snapshot_listbox.get(index)
        if " :: " in line:
            return line.split(" :: ", 1)[0]
        return line if line else None

    def load_selected_snapshot(self) -> None:
        name = self._selected_snapshot_name()
        if not name:
            messagebox.showinfo("No snapshot", "Select a snapshot to load.")
            return

        track = ProgressStore.sanitize_track(self.track_var.get())
        try:
            safe_track, data = self.progress.load(track, name)
        except Exception as err:
            messagebox.showerror("Load failed", str(err))
            return

        launch = data.get("launch")
        if isinstance(launch, dict):
            if isinstance(launch.get("track"), str):
                self.track_var.set(ProgressStore.sanitize_track(launch["track"]))
            if isinstance(launch.get("instances"), int):
                self.instances_var.set(max(1, min(12, launch["instances"])))
            if isinstance(launch.get("browser"), str):
                self.browser_var.set(launch["browser"])
            if isinstance(launch.get("auto_start_map"), bool):
                self.auto_start_map_var.set(launch["auto_start_map"])
            if isinstance(launch.get("headless_workers"), bool):
                self.headless_workers_var.set(launch["headless_workers"])

        ga_cfg = data.get("ga_config")
        if isinstance(ga_cfg, dict):
            def set_if(var: tk.Variable, key: str) -> None:
                if key in ga_cfg:
                    try:
                        var.set(ga_cfg[key])
                    except Exception:
                        pass

            set_if(self.ga_population_var, "population")
            set_if(self.ga_generations_var, "generations")
            set_if(self.ga_endless_mode_var, "endless_mode")
            set_if(self.ga_real_mode_var, "real_mode")
            set_if(self.ga_eval_seconds_var, "eval_seconds")
            set_if(self.ga_time_scale_var, "time_scale")
            set_if(self.ga_mutation_rate_var, "mutation_rate")
            set_if(self.ga_mutation_sigma_var, "mutation_sigma")
            set_if(self.ga_elites_var, "elites")

            set_if(self.ga_fall_event_penalty_var, "fall_event_penalty")
            set_if(self.ga_fall_frame_penalty_var, "fall_frame_penalty")
            set_if(self.ga_fall_depth_penalty_var, "fall_depth_penalty")
            set_if(self.ga_reset_penalty_var, "reset_frame_penalty")
            set_if(self.ga_stall_penalty_var, "stall_frame_penalty")
            set_if(self.ga_hard_fail_penalty_var, "hard_fail_penalty")

        history = data.get("history")
        if isinstance(history, dict):
            parsed: dict[str, list[tuple[int, float]]] = {
                "fitness": [],
                "checkpoint": [],
                "finish_time": [],
                "evals": [],
                "avg_speed": [],
            }
            for key in parsed:
                raw_series = history.get(key)
                if not isinstance(raw_series, list):
                    continue
                for item in raw_series:
                    if not isinstance(item, dict):
                        continue
                    try:
                        idx = int(item.get("i", 0))
                        val = float(item.get("v", 0.0))
                    except Exception:
                        continue
                    if idx > 0 and math.isfinite(val):
                        parsed[key].append((idx, val))
                history_limit = self._history_limit()
                if len(parsed[key]) > history_limit:
                    parsed[key] = parsed[key][-history_limit:]
            self.history = parsed
            max_idx = 0
            for series in parsed.values():
                for idx, _ in series:
                    if idx > max_idx:
                        max_idx = idx
            self.history_counter = max_idx

        best = data.get("best")
        self.global_best = None
        if isinstance(best, dict):
            try:
                genome_raw = [float(v) for v in best["genome"]]
                if len(genome_raw) >= PythonGATrainer.GENOME_SIZE:
                    genome = genome_raw[: PythonGATrainer.GENOME_SIZE]
                    best_checkpoint = int(best.get("max_checkpoint", 0))
                    derived_cleared = max(0, min(10, best_checkpoint // 12))
                    if derived_cleared >= 10:
                        derived_next_idx = 10
                        derived_leg_progress = 100.0
                        derived_next_dist = 0.0
                    else:
                        derived_next_idx = derived_cleared + 1
                        leg_start = derived_cleared * 12
                        leg_end = derived_next_idx * 12
                        derived_leg_progress = max(
                            0.0,
                            min(100.0, ((best_checkpoint - leg_start) / max(1.0, leg_end - leg_start)) * 100.0),
                        )
                        derived_next_dist = max(0.0, 100.0 - derived_leg_progress)
                    metrics = CandidateMetrics(
                        fitness=float(best.get("fitness", 0.0)),
                        max_checkpoint=best_checkpoint,
                        track_progress_pct=float(best.get("track_progress_pct", 0.0)),
                        first_checkpoint_progress_pct=float(best.get("first_checkpoint_progress_pct", 0.0)),
                        distance_to_first_checkpoint=float(best.get("distance_to_first_checkpoint", 0.0)),
                        checkpoints_cleared=int(best.get("checkpoints_cleared", derived_cleared)),
                        next_checkpoint_index=int(best.get("next_checkpoint_index", derived_next_idx)),
                        checkpoint_leg_progress_pct=float(best.get("checkpoint_leg_progress_pct", derived_leg_progress)),
                        distance_to_next_checkpoint_pct=float(best.get("distance_to_next_checkpoint_pct", derived_next_dist)),
                        finish_frame=(None if best.get("finish_frame") is None else int(best.get("finish_frame"))),
                        avg_speed=float(best.get("avg_speed", 0.0)),
                        max_speed=float(best.get("max_speed", 0.0)),
                        progress_reward=float(best.get("progress_reward", 0.0)),
                        speed_reward=float(best.get("speed_reward", 0.0)),
                        checkpoint_reward=float(best.get("checkpoint_reward", 0.0)),
                        finish_reward=float(best.get("finish_reward", 0.0)),
                        stability_reward=float(best.get("stability_reward", 0.0)),
                        penalty_total=float(best.get("penalty_total", 0.0)),
                        collision_cost=float(best.get("collision_cost", 0.0)),
                        airborne_frames=int(best.get("airborne_frames", 0)),
                        off_track_frames=int(best.get("off_track_frames", 0)),
                        fall_events=int(best.get("fall_events", 0)),
                        min_y=float(best.get("min_y", 0.0)),
                        reset_frames=int(best.get("reset_frames", 0)),
                        stall_frames=int(best.get("stall_frames", 0)),
                        hard_fail=bool(best.get("hard_fail", False)),
                    )
                    self.global_best = GlobalBest(genome=genome, metrics=metrics)
            except Exception:
                self.global_best = None

        trainer_snapshot = data.get("trainer_snapshot")
        self.resume_snapshot = None
        self.latest_snapshot = None
        if isinstance(trainer_snapshot, dict):
            try:
                snap = TrainerSnapshot(
                    version=int(trainer_snapshot.get("version", 1)),
                    track=str(trainer_snapshot.get("track", safe_track)),
                    config=dict(trainer_snapshot.get("config", {})),
                    generation_completed=int(trainer_snapshot.get("generation_completed", 0)),
                    eval_count=int(trainer_snapshot.get("eval_count", 0)),
                    population=list(trainer_snapshot.get("population", [])),
                    global_best=(
                        dict(trainer_snapshot["global_best"]) if isinstance(trainer_snapshot.get("global_best"), dict) else None
                    ),
                    saved_at=str(trainer_snapshot.get("saved_at", "")),
                )
                self.resume_snapshot = snap
                self.latest_snapshot = snap
            except Exception:
                self.resume_snapshot = None
                self.latest_snapshot = None

        self._apply_best_to_ui()
        self._draw_all_graphs()

        self.progress_track_var.set(f"progress/{ProgressStore.sanitize_track(self.track_var.get())}")
        self.log(f"Loaded snapshot: {name}. Trainer resume state is ready.")

    def _apply_best_to_ui(self) -> None:
        if self.global_best is None:
            self.best_fitness_var.set("-")
            self.best_checkpoint_var.set("-")
            self.best_finish_var.set("-")
            self.best_finish_time_var.set("-")
            self.track_progress_var.set("-")
            self.next_checkpoint_var.set("-")
            self.completed_checkpoints_var.set("-")
            self.first_cp_progress_var.set("-")
            self.first_cp_distance_var.set("-")
            self.first_cp_reached_var.set("-")
            self.track_progress_bar_var.set(0.0)
            self.leg_progress_bar_var.set(0.0)
            self.completion_confidence_bar_var.set(0.0)
            self.race_completion_eta_var.set("-")
            self.best_genome_text.delete("1.0", tk.END)
            self.best_genome_text.insert("1.0", "(no genome yet)")
            return

        m = self.global_best.metrics
        self.best_fitness_var.set(f"{m.fitness:.2f}")
        self.best_checkpoint_var.set(str(m.max_checkpoint))
        self.best_finish_var.set("-" if m.finish_frame is None else str(m.finish_frame))
        self.best_finish_time_var.set("-" if m.finish_frame is None else f"{m.finish_frame / 60.0:.2f}")
        self.track_progress_var.set(f"{m.track_progress_pct:.1f}%")
        self.next_checkpoint_var.set(str(m.next_checkpoint_index))
        self.completed_checkpoints_var.set(str(m.checkpoints_cleared))
        self.first_cp_progress_var.set(f"{m.checkpoint_leg_progress_pct:.1f}%")
        self.first_cp_distance_var.set(f"{m.distance_to_next_checkpoint_pct:.1f}%")
        self.first_cp_reached_var.set("Yes" if m.distance_to_next_checkpoint_pct <= 0.001 else "No")
        self.track_progress_bar_var.set(max(0.0, min(100.0, m.track_progress_pct)))
        self.leg_progress_bar_var.set(max(0.0, min(100.0, m.checkpoint_leg_progress_pct)))
        completion_confidence = (
            m.track_progress_pct * 0.62
            + m.checkpoint_leg_progress_pct * 0.24
            + min(20.0, m.avg_speed / 9.5)
            - m.fall_events * 2.8
            - max(0.0, -m.min_y - 1.8) * 2.2
        )
        self.completion_confidence_bar_var.set(max(0.0, min(100.0, completion_confidence)))
        self.progress_summary_var.set(
            f"CP {m.max_checkpoint}/120 | cleared {m.checkpoints_cleared}/10 | "
            f"next CP {m.next_checkpoint_index} in {m.distance_to_next_checkpoint_pct:.1f}% | "
            f"speed {m.avg_speed:.1f} | falls {m.fall_events}"
        )
        if m.finish_frame is not None:
            self.race_completion_eta_var.set("Complete (already solved)")

        payload = {
            "fitness": round(m.fitness, 4),
            "max_checkpoint": m.max_checkpoint,
            "track_progress_pct": round(m.track_progress_pct, 4),
            "first_checkpoint_progress_pct": round(m.first_checkpoint_progress_pct, 4),
            "distance_to_first_checkpoint": round(m.distance_to_first_checkpoint, 6),
            "checkpoints_cleared": m.checkpoints_cleared,
            "next_checkpoint_index": m.next_checkpoint_index,
            "checkpoint_leg_progress_pct": round(m.checkpoint_leg_progress_pct, 4),
            "distance_to_next_checkpoint_pct": round(m.distance_to_next_checkpoint_pct, 4),
            "finish_frame": m.finish_frame,
            "avg_speed": round(m.avg_speed, 4),
            "max_speed": round(m.max_speed, 4),
            "progress_reward": round(m.progress_reward, 4),
            "checkpoint_reward": round(m.checkpoint_reward, 4),
            "speed_reward": round(m.speed_reward, 4),
            "finish_reward": round(m.finish_reward, 4),
            "stability_reward": round(m.stability_reward, 4),
            "penalty_total": round(m.penalty_total, 4),
            "collision_cost": round(m.collision_cost, 4),
            "airborne_frames": m.airborne_frames,
            "off_track_frames": m.off_track_frames,
            "fall_events": m.fall_events,
            "min_y": round(m.min_y, 4),
            "reset_frames": m.reset_frames,
            "stall_frames": m.stall_frames,
            "hard_fail": m.hard_fail,
            "genome": [round(v, 6) for v in self.global_best.genome],
        }
        self.best_genome_text.delete("1.0", tk.END)
        self.best_genome_text.insert("1.0", json.dumps(payload, indent=2))

    def _refresh_snapshot_list(self, select_name: str | None = None) -> None:
        track = ProgressStore.sanitize_track(self.track_var.get())
        self.track_var.set(track)
        self.progress_track_var.set(f"progress/{track}")

        _, rows = self.progress.list_snapshots(track)
        self.snapshot_listbox.delete(0, tk.END)

        target_idx = None
        for idx, row in enumerate(rows):
            name = str(row.get("name", ""))
            label = str(row.get("label", "snapshot"))
            saved_at = str(row.get("saved_at", row.get("modified_at", "")))
            line = f"{name} :: {label} :: {saved_at}"
            self.snapshot_listbox.insert(tk.END, line)
            if select_name and name == select_name:
                target_idx = idx

        if self.snapshot_listbox.size() > 0:
            if target_idx is None:
                target_idx = 0
            self.snapshot_listbox.selection_clear(0, tk.END)
            self.snapshot_listbox.selection_set(target_idx)
            self.snapshot_listbox.see(target_idx)

    def _refresh_instance_progress_panel(self) -> None:
        if not hasattr(self, "instance_progress_tree"):
            return

        rows = self.browser.get_instance_progress_rows()
        tree = self.instance_progress_tree
        tree.delete(*tree.get_children())

        if not rows:
            tree.insert("", tk.END, values=("-", "-", "-", "-", "No instances launched"))
            self.instance_progress_summary_var.set("No instances launched yet.")
            return

        alive_count = 0
        headless_count = 0
        main_count = 0
        for row in rows:
            run_id = str(row.get("run_id", "-"))
            mode = str(row.get("mode", "-"))
            status = str(row.get("status", "-"))
            progress = float(row.get("progress_pct", 0.0))
            detail = str(row.get("detail", ""))
            alive = bool(row.get("alive", False))

            if alive:
                alive_count += 1
            if mode == "headless":
                headless_count += 1
            if mode == "main":
                main_count += 1

            tree.insert(
                "",
                tk.END,
                values=(
                    run_id,
                    mode,
                    status,
                    f"{progress:.0f}%",
                    detail + ("" if alive else " (closed)"),
                ),
            )

        self.instance_progress_summary_var.set(
            f"Main: {main_count} | Headless workers: {headless_count} | Alive: {alive_count}/{len(rows)}"
        )
        main_run_id = self.browser.pick_main_run_id()
        if main_run_id is None:
            self.live_game_status_var.set("No live game window yet.")
        else:
            main_run = self.browser.runs.get(main_run_id)
            if main_run is not None:
                self.live_game_status_var.set(
                    f"Live game {main_run_id}: {main_run.status} | {main_run.detail}"
                )

    # ---------- main loop ----------

    def _tick_poll_events(self) -> None:
        try:
            _cores, ram_gb, _apple_silicon = self._hardware_profile()
            low_mem = ram_gb <= 8.8
            log_drain_cap = 180 if low_mem else 240
            update_drain_cap = 140 if low_mem else 180
            drained_logs = 0
            while drained_logs < log_drain_cap:
                try:
                    message = self.log_events.get_nowait()
                except queue.Empty:
                    break
                self.log(message)
                drained_logs += 1

            drained_updates = 0
            while drained_updates < update_drain_cap:
                try:
                    update = self.events.get_nowait()
                except queue.Empty:
                    break
                self._consume_update(update)
                drained_updates += 1

            self.instances_live_var.set(f"Run instances alive: {self.browser.running_count()}")
            now_ts = time.time()
            if self.trainer_thread is not None and self.trainer_thread.is_alive():
                refresh_interval_s = 1.05 if low_mem else 0.85
            else:
                refresh_interval_s = 0.55 if low_mem else 0.35
            if (now_ts - float(self._last_instance_panel_refresh_ts)) >= refresh_interval_s:
                self._refresh_instance_progress_panel()
                self._last_instance_panel_refresh_ts = now_ts
        except Exception as err:
            try:
                self.log(f"UI poll loop error: {err}")
                self.log(traceback.format_exc().rstrip())
            except Exception:
                pass
        finally:
            try:
                poll_ms = 220 if self._hardware_profile()[1] <= 8.8 else 180
                self.root.after(poll_ms, self._tick_poll_events)
            except Exception:
                pass

    def on_close(self) -> None:
        try:
            if self.trainer_thread is not None and self.trainer_thread.is_alive():
                self.trainer_stop_event.set()
                self.trainer_thread.join(timeout=1.5)
        except Exception:
            pass

        try:
            self.browser.stop_all()
        except Exception:
            pass

        try:
            self.server.stop()
        except Exception:
            pass

        self.root.destroy()

    def run(self) -> None:
        cores, ram_gb, apple_silicon = self._hardware_profile()
        recommended_workers = self._recommended_parallel_eval_limit()
        self.log("Control center ready. Use Launch tab to open individual game windows.")
        self.log("Python GA trainer is on the Trainer tab. Progress saves to progress/<track>/.")
        self.log(
            "Hardware profile: "
            f"cores={cores}, ram={ram_gb:.1f}GB, arch={'apple-silicon' if apple_silicon else platform.machine()}, "
            f"recommended_parallel_windows={recommended_workers}"
        )
        self.log(f"Persistent log file: {os.path.relpath(self.log_file_path, self.project_dir)}")
        self.log(f"Structured error log: {os.path.relpath(self.error_log_path, self.project_dir)}")
        self.root.mainloop()


def main() -> None:
    project_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(project_dir)

    app = ControlCenterGUI(project_dir)
    app.run()


if __name__ == "__main__":
    main()
