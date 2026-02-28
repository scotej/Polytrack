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
import tkinter as tk
import urllib.parse
import webbrowser
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field
from tkinter import messagebox
from tkinter import ttk

try:
    from selenium import webdriver
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    SELENIUM_AVAILABLE = True
except Exception:  # pragma: no cover - optional dependency
    webdriver = None
    By = None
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
    def log_message(self, format: str, *args) -> None:
        pass

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Expires", "0")
        super().end_headers()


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
            driver = self.selenium_drivers.get(run.run_id)
            if driver is None:
                return False
            try:
                return len(driver.window_handles) > 0
            except Exception:
                return False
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

    def _auto_start_track_in_window(self, *, driver, track: str, timeout_s: float = 16.0) -> bool:
        if driver is None:
            return False
        if WebDriverWait is None or EC is None or By is None:
            return False

        track_label = self._track_button_label(track)
        if not track_label:
            self.logger(f"Auto-start skipped: unsupported track format '{track}'")
            return False

        def click(xpath: str, timeout: float) -> bool:
            try:
                WebDriverWait(driver, timeout).until(
                    EC.element_to_be_clickable((By.XPATH, xpath))
                ).click()
                return True
            except Exception:
                return False

        def map_started(timeout: float) -> bool:
            try:
                WebDriverWait(driver, timeout).until(
                    EC.presence_of_element_located((By.XPATH, "//button[normalize-space()='Exit']"))
                )
                return True
            except Exception:
                return False

        main_menu_timeout = max(1.5, min(timeout_s, 5.5))
        tracks_timeout = max(1.2, min(timeout_s, 3.0))
        choose_track_timeout = max(2.0, min(timeout_s, 4.5))
        play_timeout = max(2.0, min(timeout_s, 4.0))
        map_started_timeout = max(1.5, min(timeout_s, 3.2))

        for attempt in range(1, 3):
            # If map is already active in this window, done.
            if map_started(min(1.0, map_started_timeout)):
                return True

            # If we are already on track detail page, this starts immediately.
            if click("//button[contains(@class,'play') and normalize-space()='Play']", play_timeout):
                if map_started(map_started_timeout):
                    return True

            # Open track browser from main menu if needed.
            click("//button[normalize-space()='Play']", main_menu_timeout)
            click("//button[contains(.,'Official tracks') or contains(.,'Official Tracks')]", tracks_timeout)

            # Select requested official track and start.
            clicked_track = click(f"//button[contains(.,'{track_label}')]", choose_track_timeout)
            clicked_play = click("//button[contains(@class,'play') and normalize-space()='Play']", play_timeout)

            if (clicked_track or clicked_play) and map_started(map_started_timeout):
                return True

            time.sleep(0.35 * attempt)

        self.logger("Auto-start failed in one window: unable to reach active map state")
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
                      + '<div>3. Use <b>Pause + Show Best</b> to pause trainer and return here.</div>'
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

    def focus_and_prepare_run(self, *, run_id: str, track: str, show_instructions: bool = True) -> bool:
        run = self.runs.get(run_id)
        if run is None:
            return False

        driver = self.selenium_drivers.get(run_id)
        if driver is not None:
            try:
                if run.window_handle:
                    driver.switch_to.window(run.window_handle)
            except Exception:
                pass
            try:
                driver.execute_script("window.focus();")
            except Exception:
                pass

            self._auto_start_track_in_window(driver=driver, track=track, timeout_s=22.0)
            if show_instructions:
                self._inject_browser_instructions(driver=driver, track=track)
            self._set_run_state(
                run_id,
                progress_pct=100.0,
                status="focused",
                detail=f"Main window focused on {track}",
            )
            return True

        # Fallback for non-Selenium launches: open the URL again as best effort.
        try:
            webbrowser.open(run.url, new=1)
            self._set_run_state(run_id, status="focused", detail="Focused via default browser open")
            return True
        except Exception:
            return False

    def stop_all(self) -> None:
        for run_id, driver in list(self.selenium_drivers.items()):
            try:
                driver.quit()
            except Exception:
                pass
            self.logger(f"Closed {run_id} (selenium)")
        self.selenium_drivers.clear()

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
            is_headless = bool(headless_workers and self._is_worker_run(run_id))
            profile_dir = tempfile.mkdtemp(prefix=f"polytrack_selenium_{run_id}_")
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
            options.add_experimental_option("excludeSwitches", ["enable-automation"])
            options.add_experimental_option("useAutomationExtension", False)

            try:
                driver = webdriver.Chrome(options=options)
                driver.get(url)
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
                url=url,
                window_handle=handle,
                headless=is_headless,
                status="launched",
                progress_pct=52.0,
                detail="Browser launched and page loaded",
            )
            launched.append(run)
            self.runs[run_id] = run

        if auto_start_track:
            main_run_id = None
            for run in launched:
                if not run.headless:
                    main_run_id = run.run_id
                    break
            for run in launched:
                if main_run_id is not None and run.run_id != main_run_id:
                    self._set_run_state(
                        run.run_id,
                        progress_pct=100.0,
                        status="ready",
                        detail="Headless worker launched (no UI map click required)",
                    )
                    continue

                driver = self.selenium_drivers.get(run.run_id)
                self._set_run_state(run.run_id, progress_pct=76.0, status="starting", detail=f"Starting {track}")
                ok = self._auto_start_track_in_window(driver=driver, track=track, timeout_s=14.0)
                if ok:
                    self._set_run_state(run.run_id, progress_pct=100.0, status="ready", detail=f"{track} started")
                    self.logger(f"{run.run_id}: auto-started {track}")
                else:
                    self._set_run_state(
                        run.run_id,
                        progress_pct=68.0,
                        status="manual",
                        detail=f"Auto-start failed for {track}",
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
        for driver in self.selenium_drivers.values():
            try:
                if len(driver.window_handles) > 0:
                    alive += 1
            except Exception:
                pass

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
    eval_seconds: float = 10.0
    time_scale: float = 3.0
    mutation_rate: float = 0.08
    mutation_sigma: float = 0.22
    elites: int = 2

    fall_event_penalty: float = 52000.0
    fall_frame_penalty: float = 4600.0
    fall_depth_penalty: float = 14000.0
    reset_frame_penalty: float = 900.0
    stall_frame_penalty: float = 24.0
    hard_fail_penalty: float = 700000.0

    def normalized(self) -> "GAConfig":
        cfg = GAConfig(**asdict(self))

        cfg.population = max(4, min(256, int(round(cfg.population))))
        cfg.generations = max(1, min(5000, int(round(cfg.generations))))
        cfg.endless_mode = bool(cfg.endless_mode)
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
    GENOME_SIZE = 96

    def __init__(
        self,
        *,
        track: str,
        config: GAConfig,
        resume_snapshot: TrainerSnapshot | None,
        update_queue: queue.Queue[TrainerUpdate],
        log_queue: queue.Queue[str],
        stop_event: threading.Event,
    ) -> None:
        super().__init__(daemon=True)
        self.track = track
        self.config = config.normalized()
        self.resume_snapshot = resume_snapshot
        self.update_queue = update_queue
        self.log_queue = log_queue
        self.stop_event = stop_event

        # Deterministic hidden objective per track; this makes training behavior stable.
        seed_bytes = hashlib.sha256(self.track.encode("utf-8")).digest()
        self.objective_seed = int.from_bytes(seed_bytes[:8], "big")
        self.rng = random.Random(self.objective_seed ^ int(time.time() * 1_000_000))

    def run(self) -> None:
        try:
            self._run_training()
        except Exception as err:  # pragma: no cover - safety guard
            self.log_queue.put(f"Trainer error: {err}")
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
                    message=str(err),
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

    def _run_training(self) -> None:
        cfg = self.config

        target = self._target_genome(self.track)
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
                f"eval_seconds={cfg.eval_seconds:.2f}, time_scale={cfg.time_scale:.2f}"
            )
        else:
            self.log_queue.put(
                "Starting resumed Python GA run: "
                f"generation_start={generation_start}, generations={cfg.generations}, endless_mode={cfg.endless_mode}, "
                f"time_scale={cfg.time_scale:.2f}"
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
        while True:
            if self.stop_event.is_set():
                break
            if not cfg.endless_mode and generation > cfg.generations:
                break

            results: list[tuple[list[float], CandidateMetrics]] = []

            for candidate_idx, genome in enumerate(population, start=1):
                if self.stop_event.is_set():
                    break

                metrics = self._evaluate(genome, target)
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

                if global_best is None or metrics.fitness > global_best.metrics.fitness:
                    global_best = GlobalBest(genome=list(genome), metrics=metrics)
                    self.log_queue.put(
                        "New best fitness="
                        f"{metrics.fitness:.2f} checkpoint={metrics.max_checkpoint} "
                        f"falls={metrics.fall_events} min_y={metrics.min_y:.2f}"
                    )

                snapshot = self._make_snapshot(
                    generation_completed=max(0, generation - 1),
                    eval_count=eval_count,
                    population=population,
                    global_best=global_best,
                )

                self.update_queue.put(
                    TrainerUpdate(
                        kind="candidate",
                        generation=generation,
                        generations=cfg.generations,
                        endless_mode=cfg.endless_mode,
                        candidate=candidate_idx,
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

            mutation_boost = 1.0 + min(2.5, stagnation_generations * 0.18)
            adaptive_mutation_rate = min(0.6, cfg.mutation_rate * (1.0 + stagnation_generations * 0.08))
            adaptive_mutation_sigma = min(2.8, cfg.mutation_sigma * mutation_boost)
            diversity_inject_ratio = 0.0
            if stagnation_generations >= 8:
                diversity_inject_ratio = min(0.35, 0.10 + (stagnation_generations - 8) * 0.03)

            if stagnation_generations >= 4 and (stagnation_generations == 4 or stagnation_generations % 3 == 0):
                self.log_queue.put(
                    "Stagnation mitigation active: "
                    f"gens_without_best={stagnation_generations}, "
                    f"mutation_rate={adaptive_mutation_rate:.3f}, "
                    f"mutation_sigma={adaptive_mutation_sigma:.3f}, "
                    f"diversity_injection={diversity_inject_ratio:.2f}"
                )

            next_population: list[list[float]] = []

            for elite_idx in range(cfg.elites):
                next_population.append(list(results[elite_idx][0]))

            while len(next_population) < cfg.population:
                if diversity_inject_ratio > 0.0 and self.rng.random() < diversity_inject_ratio:
                    next_population.append(self._random_genome())
                    continue
                parent_a = self._tournament_select(results, k=3)
                parent_b = self._tournament_select(results, k=3)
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

    def _target_genome(self, track: str) -> list[float]:
        seed = int.from_bytes(hashlib.sha256(track.encode("utf-8")).digest()[:8], "big")
        rng = random.Random(seed)
        return [rng.uniform(-1.5, 1.5) for _ in range(self.GENOME_SIZE)]

    def _random_genome(self) -> list[float]:
        return [self.rng.uniform(-1.0, 1.0) for _ in range(self.GENOME_SIZE)]

    def _sanitize_genome(self, genome: object) -> list[float] | None:
        if not isinstance(genome, list):
            return None
        if len(genome) != self.GENOME_SIZE:
            return None
        out: list[float] = []
        for value in genome:
            try:
                v = float(value)
            except Exception:
                return None
            if not math.isfinite(v):
                return None
            out.append(max(-4.0, min(4.0, v)))
        return out

    def _tournament_select(
        self,
        ranked: list[tuple[list[float], CandidateMetrics]],
        *,
        k: int,
    ) -> list[float]:
        best_item: tuple[list[float], CandidateMetrics] | None = None
        for _ in range(max(1, k)):
            candidate = ranked[self.rng.randrange(0, len(ranked))]
            if best_item is None or candidate[1].fitness > best_item[1].fitness:
                best_item = candidate
        assert best_item is not None
        return list(best_item[0])

    def _crossover(self, a: list[float], b: list[float]) -> list[float]:
        return [a[i] if self.rng.random() < 0.5 else b[i] for i in range(self.GENOME_SIZE)]

    def _mutate(self, genome: list[float], mutation_rate: float, mutation_sigma: float) -> None:
        for idx in range(len(genome)):
            if self.rng.random() < mutation_rate:
                genome[idx] += self.rng.gauss(0.0, mutation_sigma)
                genome[idx] = max(-3.0, min(3.0, genome[idx]))

    def _evaluate(self, genome: list[float], target: list[float]) -> CandidateMetrics:
        cfg = self.config

        diff_sq_sum = 0.0
        alignment_sum = 0.0
        for g_val, t_val in zip(genome, target, strict=False):
            d = g_val - t_val
            diff_sq_sum += d * d
            alignment_sum += 1.0 - min(1.0, abs(d) / 3.0)

        diff_mse = diff_sq_sum / len(genome)
        alignment = alignment_sum / len(genome)

        noise = self.rng.gauss(0.0, 1.0)
        checkpoint_raw = 126.0 * alignment - diff_mse * 18.0 + noise * 2.8
        checkpoint = int(max(0, min(120, round(checkpoint_raw))))
        track_progress_pct = max(0.0, min(100.0, (checkpoint / 120.0) * 100.0))
        first_checkpoint_progress_pct = max(0.0, min(100.0, (checkpoint / 12.0) * 100.0))
        distance_to_first_checkpoint = max(0.0, (12.0 - checkpoint) / 12.0)

        checkpoint_span = 12
        total_checkpoints = 10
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

        avg_speed = max(0.0, min(330.0, 210 * alignment - diff_mse * 18 + noise * 5.5))
        max_speed = max(0.0, min(370.0, avg_speed + 20 + self.rng.random() * 35))

        collision_cost = max(0.0, diff_mse * 7.5 + abs(noise) * 0.8)
        airborne_frames = max(0, int(diff_mse * 8 + self.rng.random() * 4))

        fall_base = diff_mse * 3.8 + max(0.0, 1.0 - alignment) * 4.4 + abs(noise) * 0.08
        fall_events = max(0, int(fall_base + self.rng.random() * 0.7 - 0.55))
        off_track_frames = max(0, int(diff_mse * 36 + fall_events * 11 + self.rng.random() * 8))
        reset_frames = max(0, int(diff_mse * 6 + self.rng.random() * 3))

        stall_frames = max(
            0,
            int((1.0 - min(1.0, avg_speed / 170.0)) * 35 + diff_mse * 5 + self.rng.random() * 7),
        )

        min_y = -1.0 - diff_mse * 2.8 - fall_events * 0.45 + self.rng.gauss(0.0, 0.35)
        hard_fail = bool(min_y < -12.0 or fall_events > 9)

        finish_frame: int | None
        if checkpoint >= 118 and fall_events <= 1 and avg_speed > 145 and not hard_fail:
            finish_frame = max(55, int(950 - alignment * 640 + diff_mse * 44 + self.rng.random() * 20))
        else:
            finish_frame = None

        progress_reward = track_progress_pct * 1400.0
        checkpoint_reward = checkpoints_cleared * 110000.0 + checkpoint_leg_progress_pct * 850.0
        speed_reward = avg_speed * 160.0 + max_speed * 38.0
        stability_reward = max(0.0, (1.0 - min(1.0, collision_cost / 18.0))) * 12000.0
        stability_reward += max(0.0, 4200.0 - airborne_frames * 90.0)
        finish_reward = 0.0

        penalty_total = 0.0
        penalty_total += collision_cost * 8.0
        penalty_total += airborne_frames * 2.0
        penalty_total += off_track_frames * cfg.fall_frame_penalty
        penalty_total += fall_events * cfg.fall_event_penalty
        penalty_total += reset_frames * cfg.reset_frame_penalty
        penalty_total += stall_frames * cfg.stall_frame_penalty
        penalty_total += distance_to_next_checkpoint_pct * 180.0

        if finish_frame is not None:
            finish_reward += 1_100_000.0
            finish_reward += max(0.0, 2200.0 - float(finish_frame))
            finish_reward -= finish_frame * 180.0
            if fall_events == 0 and reset_frames == 0:
                finish_reward += 140_000.0

        if min_y < -5.2:
            penalty_total += (-5.2 - min_y) * cfg.fall_depth_penalty
        if hard_fail:
            penalty_total += cfg.hard_fail_penalty

        fitness = progress_reward + checkpoint_reward + speed_reward + stability_reward + finish_reward - penalty_total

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

    def __init__(self, project_dir: str) -> None:
        self.project_dir = project_dir
        self.server = StaticServer(project_dir)
        self.browser = BrowserRunManager(self.log)
        self.progress = ProgressStore(project_dir)

        self.root = tk.Tk()
        self.root.title("PolyTrack Python Control Center")
        self.root.geometry("1280x940")
        self.root.minsize(1080, 820)

        self.events: queue.Queue[TrainerUpdate] = queue.Queue()
        self.log_events: queue.Queue[str] = queue.Queue()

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
        self.ga_eval_seconds_var = tk.DoubleVar(value=10.0)
        self.ga_time_scale_var = tk.DoubleVar(value=3.0)
        self.ga_mutation_rate_var = tk.DoubleVar(value=0.08)
        self.ga_mutation_sigma_var = tk.DoubleVar(value=0.22)
        self.ga_elites_var = tk.IntVar(value=2)

        self.ga_fall_event_penalty_var = tk.DoubleVar(value=52000.0)
        self.ga_fall_frame_penalty_var = tk.DoubleVar(value=4600.0)
        self.ga_fall_depth_penalty_var = tk.DoubleVar(value=14000.0)
        self.ga_reset_penalty_var = tk.DoubleVar(value=900.0)
        self.ga_stall_penalty_var = tk.DoubleVar(value=24.0)
        self.ga_hard_fail_penalty_var = tk.DoubleVar(value=700000.0)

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

        self.autosave_enabled_var = tk.BooleanVar(value=True)
        self.autosave_status_var = tk.StringVar(value="Autosave: pending")
        self.autosave_last_var = tk.StringVar(value="-")
        self.autosave_max_count_var = tk.IntVar(value=20)

        self.save_label_var = tk.StringVar(value="summer1_session")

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
            "5) Use Pause + Show Best to pause trainer and jump to main run window\\n"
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
        ttk.Label(
            config,
            text=(
                "Fitness combines checkpoint progress + checkpoint clears + speed + stability rewards, "
                "with strong penalties for falls/off-track/reset/stall/depth/hard-fail and large finish bonuses."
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
        kv_row(stats, "ETA to First Race Completion", self.race_completion_eta_var, 3)
        kv_row(stats, "Evals / Min", self.evals_min_var, 4)
        kv_row(stats, "Best Fitness", self.best_fitness_var, 5)
        kv_row(stats, "Best Checkpoint", self.best_checkpoint_var, 6)
        kv_row(stats, "Best Finish Frame", self.best_finish_var, 7)
        kv_row(stats, "Best Finish Time (s)", self.best_finish_time_var, 8)
        kv_row(stats, "Current Track Progress", self.track_progress_var, 9)
        kv_row(stats, "Next Checkpoint", self.next_checkpoint_var, 10)
        kv_row(stats, "Cleared Checkpoints", self.completed_checkpoints_var, 11)
        kv_row(stats, "Current Leg Progress", self.first_cp_progress_var, 12)
        kv_row(stats, "Dist to Next CP (%)", self.first_cp_distance_var, 13)
        kv_row(stats, "Leg Complete", self.first_cp_reached_var, 14)
        kv_row(stats, "Current Avg Speed", self.avg_speed_var, 15)
        kv_row(stats, "Current Fall Events", self.falls_var, 16)
        kv_row(stats, "Current Min Y", self.min_y_var, 17)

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

        ttk.Label(
            frame,
            text=(
                "Graphs use edge-zoomed X scaling (exponential-like) so early and late training behavior "
                "are both easier to inspect."
            ),
        ).pack(anchor=tk.W, pady=(0, 6))

        self.canvas_fitness = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)
        self.canvas_checkpoint = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)
        self.canvas_finish = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)
        self.canvas_pace = tk.Canvas(frame, width=1080, height=170, bg="#0f1c24", highlightthickness=1)

        self.canvas_fitness.pack(fill=tk.X, pady=(0, 8))
        self.canvas_checkpoint.pack(fill=tk.X, pady=(0, 8))
        self.canvas_finish.pack(fill=tk.X, pady=(0, 8))
        self.canvas_pace.pack(fill=tk.X, pady=(0, 0))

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
        if hasattr(self, "log_text"):
            self.log_text.insert(tk.END, f"[{stamp}] {message}\n")
            self.log_text.see(tk.END)

    def _queue_log(self, message: str) -> None:
        self.log_events.put(message)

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

    def _collect_launch(self) -> tuple[str, int, str] | None:
        track = ProgressStore.sanitize_track(self.track_var.get())
        self.track_var.set(track)

        try:
            runs = int(self.instances_var.get())
        except Exception:
            messagebox.showerror("Invalid instances", "Instances must be an integer.")
            return None
        runs = max(1, min(12, runs))
        self.instances_var.set(runs)

        browser = self.browser_var.get().strip() or "auto"
        return track, runs, browser

    def launch_windows(self) -> None:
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
        cores = max(2, int(os.cpu_count() or 8))
        windows = max(1, min(12, cores // 2))
        population = max(24, min(192, windows * 14))
        elites = max(2, min(16, population // 16))

        self.instances_var.set(windows)
        self.browser_var.set("auto")
        self.auto_start_map_var.set(True)
        self.headless_workers_var.set(windows > 1)

        self.ga_population_var.set(population)
        self.ga_generations_var.set(200)
        self.ga_endless_mode_var.set(True)
        self.ga_eval_seconds_var.set(8.0)
        self.ga_time_scale_var.set(7.5)
        self.ga_mutation_rate_var.set(0.09)
        self.ga_mutation_sigma_var.set(0.26)
        self.ga_elites_var.set(elites)

        # Strong anti-fall profile for safer policy search.
        self.ga_fall_event_penalty_var.set(92_000.0)
        self.ga_fall_frame_penalty_var.set(7_000.0)
        self.ga_fall_depth_penalty_var.set(22_000.0)
        self.ga_reset_penalty_var.set(1_650.0)
        self.ga_stall_penalty_var.set(36.0)
        self.ga_hard_fail_penalty_var.set(950_000.0)

        self.log(
            "Applied CPU-based recommendations: "
            f"windows={windows} (run1 visible + workers headless), population={population}, elites={elites}, "
            "endless mode=on."
        )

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

        self.trainer_stop_event = threading.Event()
        self.trainer_thread = PythonGATrainer(
            track=track,
            config=cfg,
            resume_snapshot=self.resume_snapshot,
            update_queue=self.events,
            log_queue=self.log_events,
            stop_event=self.trainer_stop_event,
        )

        self.resume_snapshot = None
        self.trainer_thread.start()
        self.trainer_state_var.set("Trainer: running (endless)" if cfg.endless_mode else "Trainer: running")
        self.start_train_btn.configure(state=tk.DISABLED)
        self.stop_train_btn.configure(state=tk.NORMAL)
        self.log("Started Python GA trainer")

    def stop_training(self) -> None:
        if self.trainer_thread is None or not self.trainer_thread.is_alive():
            self.log("Trainer is not running")
            return
        self.trainer_stop_event.set()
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

    def pause_and_show_best(self) -> None:
        if self.trainer_thread is not None and self.trainer_thread.is_alive():
            self.trainer_stop_event.set()
            self.trainer_state_var.set("Trainer: pausing")
            self.log("Pause requested. Trainer is stopping.")
        else:
            self.log("Trainer is already paused.")

        if not self._ensure_at_least_one_run_window():
            return

        run_id = self.browser.pick_focus_run_id()
        if run_id is None:
            self.log("No run window available to show.")
            return

        track = ProgressStore.sanitize_track(self.track_var.get())
        ok = self.browser.focus_and_prepare_run(run_id=run_id, track=track, show_instructions=True)
        if ok:
            self.log(f"Showing main browser window: {run_id} (track={track}).")
        else:
            fallback = self.browser.pick_main_run_id()
            if fallback is not None and fallback != run_id:
                ok2 = self.browser.focus_and_prepare_run(run_id=fallback, track=track, show_instructions=True)
                if ok2:
                    self.log(f"Showing fallback browser window: {fallback} (track={track}).")
                    return
            self.log(f"Could not focus/prepare {run_id} automatically.")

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
            self.race_completion_eta_var.set("Insufficient trend data")
        else:
            self.race_completion_eta_var.set(self._format_duration(race_eta_seconds))

        self._draw_all_graphs()

        if update.kind == "finished":
            self.trainer_state_var.set("Trainer: idle")
            self.start_train_btn.configure(state=tk.NORMAL)
            self.stop_train_btn.configure(state=tk.DISABLED)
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
        if len(series) > self.HISTORY_MAX:
            del series[: len(series) - self.HISTORY_MAX]

    # ---------- graphs ----------

    def _draw_all_graphs(self) -> None:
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
                if len(parsed[key]) > self.HISTORY_MAX:
                    parsed[key] = parsed[key][-self.HISTORY_MAX :]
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
                genome = [float(v) for v in best["genome"]]
                if len(genome) == PythonGATrainer.GENOME_SIZE:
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

    # ---------- main loop ----------

    def _tick_poll_events(self) -> None:
        while True:
            try:
                message = self.log_events.get_nowait()
            except queue.Empty:
                break
            self.log(message)

        while True:
            try:
                update = self.events.get_nowait()
            except queue.Empty:
                break
            self._consume_update(update)

        self.instances_live_var.set(f"Run instances alive: {self.browser.running_count()}")
        self._refresh_instance_progress_panel()
        self.root.after(140, self._tick_poll_events)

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
        self.log("Control center ready. Use Launch tab to open individual game windows.")
        self.log("Python GA trainer is on the Trainer tab. Progress saves to progress/<track>/.")
        self.root.mainloop()


def main() -> None:
    project_dir = os.path.dirname(os.path.abspath(__file__))
    os.chdir(project_dir)

    app = ControlCenterGUI(project_dir)
    app.run()


if __name__ == "__main__":
    main()
