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


class BrowserRunManager:
    def __init__(self, logger) -> None:
        self.logger = logger
        self.runs: dict[str, RunWindow] = {}
        self.selenium_drivers: dict[str, object] = {}

    def _supports_selenium_launch(self, spec: BrowserSpec | None) -> bool:
        if not SELENIUM_AVAILABLE:
            return False
        if spec is None:
            return False
        return spec.name in {"chrome", "chromium", "edge"}

    @staticmethod
    def _track_button_label(track: str) -> str | None:
        match = re.fullmatch(r"(summer|winter|desert)([0-9]+)", track.strip().lower())
        if not match:
            return None
        season = match.group(1).capitalize()
        num = match.group(2)
        return f"{season} {num}"

    def _auto_start_track_in_window(self, *, driver, track: str, timeout_s: float = 35.0) -> bool:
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

        for attempt in range(1, 4):
            # If map is already active in this window, done.
            if map_started(1.2):
                return True

            # If we are already on track detail page, this starts immediately.
            if click("//button[contains(@class,'play') and normalize-space()='Play']", 1.5):
                if map_started(3.5):
                    return True

            # Open track browser from main menu if needed.
            click("//button[normalize-space()='Play']", min(timeout_s, 12.0))
            click("//button[contains(.,'Official tracks') or contains(.,'Official Tracks')]", 2.5)

            # Select requested official track and start.
            clicked_track = click(f"//button[contains(.,'{track_label}')]", 8.0)
            clicked_play = click("//button[contains(@class,'play') and normalize-space()='Play']", 8.0)

            if (clicked_track or clicked_play) and map_started(4.0):
                return True

            time.sleep(0.8 * attempt)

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
        # Prefer run1 if available; otherwise pick lexicographically first.
        keys = sorted(self.runs.keys(), key=lambda run_id: (0 if run_id == "run1" else 1, run_id))
        return keys[0]

    def focus_and_prepare_run(self, *, run_id: str, track: str, show_instructions: bool = True) -> bool:
        run = self.runs.get(run_id)
        if run is None:
            return False

        driver = self.selenium_drivers.get(run_id)
        if driver is not None:
            try:
                driver.execute_script("window.focus();")
            except Exception:
                return False

            self._auto_start_track_in_window(driver=driver, track=track, timeout_s=22.0)
            if show_instructions:
                self._inject_browser_instructions(driver=driver, track=track)
            return True

        # Fallback for non-Selenium launches: open the URL again as best effort.
        try:
            webbrowser.open(run.url, new=1)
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
    ) -> list[RunWindow]:
        if webdriver is None:
            raise RuntimeError("Selenium WebDriver is unavailable")

        launched: list[RunWindow] = []
        for idx, (run_id, url) in enumerate(urls):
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
            )
            launched.append(run)
            self.runs[run_id] = run

        if auto_start_track:
            for run in launched:
                driver = self.selenium_drivers.get(run.run_id)
                ok = self._auto_start_track_in_window(driver=driver, track=track)
                if ok:
                    self.logger(f"{run.run_id}: auto-started {track}")
                else:
                    self.logger(f"{run.run_id}: auto-start failed, manual start may be required")

        # Put clear instructions on the primary run window.
        if launched:
            first_driver = self.selenium_drivers.get(launched[0].run_id)
            self._inject_browser_instructions(driver=first_driver, track=track)

        return launched

    def _launch_with_subprocess(
        self,
        *,
        spec: BrowserSpec | None,
        urls: list[tuple[str, str]],
    ) -> list[RunWindow]:
        launched: list[RunWindow] = []

        for idx, (run_id, url) in enumerate(urls):
            if spec is None:
                webbrowser.open(url, new=1)
                run = RunWindow(
                    run_id=run_id,
                    process=None,
                    profile_dir=None,
                    launched_at=time.time(),
                    url=url,
                )
                launched.append(run)
                self.runs[run_id] = run
                continue

            profile_dir = tempfile.mkdtemp(prefix=f"polytrack_{run_id}_")
            if spec.chromium_family:
                cmd = [spec.executable, *chromium_flags(profile_dir, idx), url]
            elif spec.name == "firefox":
                cmd = [
                    spec.executable,
                    "-no-remote",
                    "-new-window",
                    "-profile",
                    profile_dir,
                    url,
                ]
            else:
                cmd = [spec.executable, url]

            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            run = RunWindow(
                run_id=run_id,
                process=proc,
                profile_dir=profile_dir,
                launched_at=time.time(),
                url=url,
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
                return self._launch_with_selenium(
                    spec=spec,  # type: ignore[arg-type]
                    track=track,
                    urls=urls,
                    auto_start_track=auto_start_track,
                )
            except Exception as err:
                self.logger(f"Selenium launch failed: {err}. Falling back to direct browser launch.")
                self.stop_all()

        if auto_start_track:
            self.logger(
                "Auto-start requires Selenium with Chromium/Edge. Current launch path cannot auto-click map UI."
            )

        return self._launch_with_subprocess(spec=spec, urls=urls)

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
    finish_frame: int | None
    avg_speed: float
    max_speed: float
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

            next_population: list[list[float]] = []

            for elite_idx in range(cfg.elites):
                next_population.append(list(results[elite_idx][0]))

            while len(next_population) < cfg.population:
                parent_a = self._tournament_select(results, k=3)
                parent_b = self._tournament_select(results, k=3)
                child = self._crossover(parent_a, parent_b)
                self._mutate(child, cfg.mutation_rate, cfg.mutation_sigma)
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
        checkpoint = int(max(0, min(120, round(70 * alignment - diff_mse * 4.5 + noise * 1.4))))
        track_progress_pct = max(0.0, min(100.0, (checkpoint / 120.0) * 100.0))
        first_checkpoint_progress_pct = max(0.0, min(100.0, (checkpoint / 12.0) * 100.0))
        distance_to_first_checkpoint = max(0.0, (12.0 - checkpoint) / 12.0)
        avg_speed = max(0.0, min(330.0, 210 * alignment - diff_mse * 18 + noise * 5.5))
        max_speed = max(0.0, min(370.0, avg_speed + 20 + self.rng.random() * 35))

        collision_cost = max(0.0, diff_mse * 7.5 + abs(noise) * 0.8)
        airborne_frames = max(0, int(diff_mse * 8 + self.rng.random() * 4))

        fall_events = max(0, int(diff_mse * 3.4 + max(0.0, 1.8 - alignment) * 2.2 + self.rng.random() * 1.5))
        off_track_frames = max(0, int(diff_mse * 36 + fall_events * 11 + self.rng.random() * 8))
        reset_frames = max(0, int(diff_mse * 6 + self.rng.random() * 3))

        stall_frames = max(
            0,
            int((1.0 - min(1.0, avg_speed / 170.0)) * 35 + diff_mse * 5 + self.rng.random() * 7),
        )

        min_y = -1.0 - diff_mse * 2.8 - fall_events * 0.45 + self.rng.gauss(0.0, 0.35)
        hard_fail = bool(min_y < -12.0 or fall_events > 9)

        finish_frame: int | None
        if checkpoint >= 98 and fall_events == 0 and avg_speed > 120:
            finish_frame = max(60, int(1100 - alignment * 720 + diff_mse * 60 + self.rng.random() * 24))
        else:
            finish_frame = None

        fitness = 0.0
        fitness += checkpoint * 15000
        fitness += avg_speed * 110
        fitness += max_speed * 24

        fitness -= collision_cost * 7.5
        fitness -= airborne_frames * 1.2
        fitness -= off_track_frames * cfg.fall_frame_penalty
        fitness -= fall_events * cfg.fall_event_penalty
        fitness -= reset_frames * cfg.reset_frame_penalty
        fitness -= stall_frames * cfg.stall_frame_penalty

        if finish_frame is not None:
            fitness += 350000
            fitness -= finish_frame * 70

        if min_y < -5.2:
            fitness -= (-5.2 - min_y) * cfg.fall_depth_penalty
        if hard_fail:
            fitness -= cfg.hard_fail_penalty

        return CandidateMetrics(
            fitness=fitness,
            max_checkpoint=checkpoint,
            track_progress_pct=track_progress_pct,
            first_checkpoint_progress_pct=first_checkpoint_progress_pct,
            distance_to_first_checkpoint=distance_to_first_checkpoint,
            finish_frame=finish_frame,
            avg_speed=avg_speed,
            max_speed=max_speed,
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

        metrics = CandidateMetrics(
            fitness=n_float("fitness", -1e15),
            max_checkpoint=max(0, n_int("max_checkpoint", 0)),
            track_progress_pct=max(0.0, min(100.0, n_float("track_progress_pct", 0.0))),
            first_checkpoint_progress_pct=max(0.0, min(100.0, n_float("first_checkpoint_progress_pct", 0.0))),
            distance_to_first_checkpoint=max(0.0, n_float("distance_to_first_checkpoint", 0.0)),
            finish_frame=finish_frame,
            avg_speed=max(0.0, n_float("avg_speed", 0.0)),
            max_speed=max(0.0, n_float("max_speed", 0.0)),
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
            "finish_frame": m.finish_frame,
            "avg_speed": round(m.avg_speed, 4),
            "max_speed": round(m.max_speed, 4),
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
        os.makedirs(self.base_dir, exist_ok=True)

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
        self._tick_poll_events()

    def _build_state(self) -> None:
        self.track_var = tk.StringVar(value="summer1")
        self.instances_var = tk.IntVar(value=4)
        self.browser_var = tk.StringVar(value="auto")
        self.auto_start_map_var = tk.BooleanVar(value=True)

        self.server_var = tk.StringVar(value="Server: stopped")
        self.base_url_var = tk.StringVar(value="Base URL: -")
        self.instances_live_var = tk.StringVar(value="Run windows alive: 0")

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
        self.evals_min_var = tk.StringVar(value="0.00")
        self.track_progress_var = tk.StringVar(value="-")
        self.first_cp_progress_var = tk.StringVar(value="-")
        self.first_cp_distance_var = tk.StringVar(value="-")
        self.first_cp_reached_var = tk.StringVar(value="-")
        self.avg_speed_var = tk.StringVar(value="-")
        self.falls_var = tk.StringVar(value="-")
        self.min_y_var = tk.StringVar(value="-")
        self.trainer_state_var = tk.StringVar(value="Trainer: idle")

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
                "Track defaults to summer1. Auto-start requires Selenium + Chromium/Edge."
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

        buttons = ttk.Frame(config)
        buttons.pack(fill=tk.X, pady=(12, 0))
        self.start_train_btn = ttk.Button(buttons, text="Start Training", command=self.start_training)
        self.start_train_btn.pack(side=tk.LEFT)
        self.stop_train_btn = ttk.Button(buttons, text="Stop Training", command=self.stop_training)
        self.stop_train_btn.pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(
            buttons,
            text="Pause + Show Best",
            command=self.pause_and_show_best,
        ).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(buttons, text="Reset History", command=self.reset_history).pack(side=tk.LEFT, padx=(8, 0))

        stats = ttk.LabelFrame(self.tab_train, text="Live Stats", padding=10)
        stats.pack(fill=tk.X, pady=(10, 0))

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
        kv_row(stats, "Evals / Min", self.evals_min_var, 3)
        kv_row(stats, "Best Fitness", self.best_fitness_var, 4)
        kv_row(stats, "Best Checkpoint", self.best_checkpoint_var, 5)
        kv_row(stats, "Best Finish Frame", self.best_finish_var, 6)
        kv_row(stats, "Best Finish Time (s)", self.best_finish_time_var, 7)
        kv_row(stats, "Current Track Progress", self.track_progress_var, 8)
        kv_row(stats, "Current 1st CP Progress", self.first_cp_progress_var, 9)
        kv_row(stats, "Dist to 1st CP (%)", self.first_cp_distance_var, 10)
        kv_row(stats, "1st CP Reached", self.first_cp_reached_var, 11)
        kv_row(stats, "Current Avg Speed", self.avg_speed_var, 12)
        kv_row(stats, "Current Fall Events", self.falls_var, 13)
        kv_row(stats, "Current Min Y", self.min_y_var, 14)

        stats.grid_columnconfigure(0, weight=1)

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
                "graph histories, and current best metrics."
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
        base = self.server.start()
        self.server_var.set("Server: running")
        self.base_url_var.set(f"Base URL: {base}")

        launched = self.browser.launch_runs(
            base_url=base,
            browser_choice=browser,
            track=track,
            run_count=runs,
            auto_start_track=bool(self.auto_start_map_var.get()),
        )
        self.instances_live_var.set(f"Run windows alive: {self.browser.running_count()}")
        self.log(f"Launched {len(launched)} individual run windows for track={track}")

    def relaunch_windows(self) -> None:
        self.launch_windows()

    def close_windows(self) -> None:
        self.browser.stop_all()
        self.instances_live_var.set("Run windows alive: 0")
        self.log("Closed all run windows")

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
        if self.browser.running_count() > 0 and self.browser.runs:
            return True

        launch = self._collect_launch()
        if launch is None:
            return False
        track, _runs, browser = launch

        base = self.server.start()
        self.server_var.set("Server: running")
        self.base_url_var.set(f"Base URL: {base}")

        launched = self.browser.launch_runs(
            base_url=base,
            browser_choice=browser,
            track=track,
            run_count=1,
            auto_start_track=bool(self.auto_start_map_var.get()),
        )
        self.instances_live_var.set(f"Run windows alive: {self.browser.running_count()}")
        if not launched:
            self.log("Could not launch a main run window.")
            return False
        self.log("Launched one main run window.")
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

        run_id = self.browser.pick_main_run_id()
        if run_id is None:
            self.log("No run window available to show.")
            return

        track = ProgressStore.sanitize_track(self.track_var.get())
        ok = self.browser.focus_and_prepare_run(run_id=run_id, track=track, show_instructions=True)
        if ok:
            self.log(f"Showing main browser window: {run_id} (track={track}).")
        else:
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
        self.evals_min_var.set("0.00")
        self.track_progress_var.set("-")
        self.first_cp_progress_var.set("-")
        self.first_cp_distance_var.set("-")
        self.first_cp_reached_var.set("-")
        self.avg_speed_var.set("-")
        self.falls_var.set("-")
        self.min_y_var.set("-")

        self.best_genome_text.delete("1.0", tk.END)
        self.best_genome_text.insert("1.0", "(no genome yet)")
        self._draw_all_graphs()
        self.log("Reset in-memory training history")

    @staticmethod
    def _format_eta(*, eta_seconds: float | None, remaining_evals: int | None, endless_mode: bool) -> str:
        if endless_mode:
            return "Endless mode"
        if eta_seconds is None:
            return "-"
        seconds = max(0, int(round(eta_seconds)))
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60
        if hours > 0:
            base = f"{hours}h {minutes}m {secs}s"
        elif minutes > 0:
            base = f"{minutes}m {secs}s"
        else:
            base = f"{secs}s"
        if remaining_evals is not None:
            return f"{base} ({remaining_evals} evals left)"
        return base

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
                "finish_frame": update.best.metrics.finish_frame,
                "avg_speed": round(update.best.metrics.avg_speed, 4),
                "max_speed": round(update.best.metrics.max_speed, 4),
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
            self.first_cp_progress_var.set(f"{m.first_checkpoint_progress_pct:.1f}%")
            self.first_cp_distance_var.set(f"{m.distance_to_first_checkpoint * 100.0:.1f}%")
            self.first_cp_reached_var.set("Yes" if m.first_checkpoint_progress_pct >= 100.0 else "No")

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
                "finish_frame": self.global_best.metrics.finish_frame,
                "avg_speed": round(self.global_best.metrics.avg_speed, 4),
                "max_speed": round(self.global_best.metrics.max_speed, 4),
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
                    metrics = CandidateMetrics(
                        fitness=float(best.get("fitness", 0.0)),
                        max_checkpoint=int(best.get("max_checkpoint", 0)),
                        track_progress_pct=float(best.get("track_progress_pct", 0.0)),
                        first_checkpoint_progress_pct=float(best.get("first_checkpoint_progress_pct", 0.0)),
                        distance_to_first_checkpoint=float(best.get("distance_to_first_checkpoint", 0.0)),
                        finish_frame=(None if best.get("finish_frame") is None else int(best.get("finish_frame"))),
                        avg_speed=float(best.get("avg_speed", 0.0)),
                        max_speed=float(best.get("max_speed", 0.0)),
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
            self.first_cp_progress_var.set("-")
            self.first_cp_distance_var.set("-")
            self.first_cp_reached_var.set("-")
            self.best_genome_text.delete("1.0", tk.END)
            self.best_genome_text.insert("1.0", "(no genome yet)")
            return

        m = self.global_best.metrics
        self.best_fitness_var.set(f"{m.fitness:.2f}")
        self.best_checkpoint_var.set(str(m.max_checkpoint))
        self.best_finish_var.set("-" if m.finish_frame is None else str(m.finish_frame))
        self.best_finish_time_var.set("-" if m.finish_frame is None else f"{m.finish_frame / 60.0:.2f}")
        self.track_progress_var.set(f"{m.track_progress_pct:.1f}%")
        self.first_cp_progress_var.set(f"{m.first_checkpoint_progress_pct:.1f}%")
        self.first_cp_distance_var.set(f"{m.distance_to_first_checkpoint * 100.0:.1f}%")
        self.first_cp_reached_var.set("Yes" if m.first_checkpoint_progress_pct >= 100.0 else "No")

        payload = {
            "fitness": round(m.fitness, 4),
            "max_checkpoint": m.max_checkpoint,
            "track_progress_pct": round(m.track_progress_pct, 4),
            "first_checkpoint_progress_pct": round(m.first_checkpoint_progress_pct, 4),
            "distance_to_first_checkpoint": round(m.distance_to_first_checkpoint, 6),
            "finish_frame": m.finish_frame,
            "avg_speed": round(m.avg_speed, 4),
            "max_speed": round(m.max_speed, 4),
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

        self.instances_live_var.set(f"Run windows alive: {self.browser.running_count()}")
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
