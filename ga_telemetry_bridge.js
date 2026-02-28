/* PolyTrack GA telemetry/control bridge.
 * - Hooks simulation worker updates and publishes GA-friendly telemetry.
 * - Adds low-latency control commands for external GA trainers.
 * - Transport: BroadcastChannel + localStorage fallback for reliability.
 */
(function () {
  "use strict";

  function readQueryParam(name) {
    try {
      var params = new URLSearchParams(window.location.search);
      return params.get(name);
    } catch (err) {
      return null;
    }
  }

  function readRunId() {
    var raw = readQueryParam("gaRunId");
    if (!raw) {
      return "run1";
    }
    var normalized = String(raw).replace(/[^A-Za-z0-9_-]/g, "").slice(0, 40);
    return normalized || "run1";
  }

  var RUN_ID = readRunId();
  var TRACK_PROFILE = (readQueryParam("gaTrack") || "summer1").toLowerCase();
  var AUTO_START_RAW = String(readQueryParam("gaAutoStart") || "").toLowerCase();
  var AUTO_START_ENABLED =
    AUTO_START_RAW === "1" ||
    AUTO_START_RAW === "true" ||
    AUTO_START_RAW === "yes" ||
    AUTO_START_RAW === "on";

  var TELEMETRY_CHANNEL_NAME = "polytrack_ga_telemetry_v1_" + RUN_ID;
  var CONTROL_CHANNEL_NAME = "polytrack_ga_control_v1_" + RUN_ID;

  var STORAGE_KEY = "polytrack_ga_telemetry_latest_v1_" + RUN_ID;
  var ERROR_KEY = "polytrack_ga_telemetry_error_v1_" + RUN_ID;
  var LISTENER_KEY = "polytrack_ga_telemetry_listener_v1_" + RUN_ID;

  var STATUS_INTERVAL_MS = 700;
  var STATUS_HEARTBEAT_MS = 1800;
  var INACTIVE_TIMEOUT_MS = 2000;
  var LISTENER_TTL_MS = 5000;

  var DEFAULT_TELEMETRY_EMIT_INTERVAL_MS = 250;
  var MIN_TELEMETRY_EMIT_INTERVAL_MS = 16;
  var MAX_TELEMETRY_EMIT_INTERVAL_MS = 2000;

  var DEFAULT_CONTROL_MIN_INTERVAL_MS = 30;
  var MIN_CONTROL_MIN_INTERVAL_MS = 8;
  var MAX_CONTROL_MIN_INTERVAL_MS = 500;

  var STORAGE_TELEMETRY_MIN_INTERVAL_MS = 1200;
  var DEFAULT_CONTROL_TTL_MS = 160;
  var MIN_CONTROL_TTL_MS = 40;
  var MAX_CONTROL_TTL_MS = 5000;

  var SIM_MESSAGE_TYPE_CONTROL_CAR = 6;
  var SIM_MESSAGE_TYPE_CREATE_CAR = 3;
  var SIM_MESSAGE_TYPE_DELETE_CAR = 4;
  var SIM_MESSAGE_TYPE_START_CAR = 5;

  var telemetryChannel = null;
  var controlChannel = null;
  try {
    telemetryChannel = new BroadcastChannel(TELEMETRY_CHANNEL_NAME);
  } catch (err) {
    telemetryChannel = null;
  }
  try {
    controlChannel = new BroadcastChannel(CONTROL_CHANNEL_NAME);
  } catch (err) {
    controlChannel = null;
  }

  var runtimeConfig = {
    emitIntervalMs: DEFAULT_TELEMETRY_EMIT_INTERVAL_MS,
    detailLevel: "full",
    controlMinIntervalMs: DEFAULT_CONTROL_MIN_INTERVAL_MS,
  };

  var storageSeq = 0;
  var sessionId = 0;
  var sessionActive = false;
  var lastActiveTick = 0;
  var lastStatusTick = 0;
  var lastTelemetryEmitTick = 0;
  var lastStorageTelemetryTick = 0;
  var lastListenerPingTick = 0;
  var hasActiveListener = false;

  var activeSimulationWorker = null;

  var controlOverride = null;
  var controlOverrideExpiryTick = 0;
  var controlOverrideCarId = null;
  var preferredControlCarId = null;
  var controllableCarIds = Object.create(null);
  var replayCarIds = Object.create(null);
  var knownCarIdMax = -1;
  var lastCreateCarTemplate = null;
  var spawnedControlCarId = null;
  var lastSpawnAttemptTick = 0;
  var pendingResetPulse = false;

  var lastControlSentTick = 0;
  var lastControlSentState = null;
  var lastControlSentCarId = null;

  var lastFrameByCarId = Object.create(null);
  var lastPositionByCarId = Object.create(null);

  var hookSet = typeof WeakSet === "function" ? new WeakSet() : null;
  var workerRealtimeHint = typeof WeakMap === "function" ? new WeakMap() : null;
  var HOOK_FLAG = "__gaTelemetryHookedWorkerV2";
  var AUTO_START_TRACK_LABEL = null;
  var autoStartDone = !AUTO_START_ENABLED;
  var autoStartStartTick = Date.now();
  var autoStartLastTick = 0;
  var autoStartLastAction = "";
  var autoStartWatchExitCycles = 0;
  var autoStartLastEscapeTick = 0;

  window.__polytrackGaTelemetryBridgeLoaded = true;
  window.__polytrackGaRunId = RUN_ID;

  function countTrueEntries(mapObj) {
    if (!mapObj || typeof mapObj !== "object") {
      return 0;
    }
    var count = 0;
    for (var key in mapObj) {
      if (!Object.prototype.hasOwnProperty.call(mapObj, key)) {
        continue;
      }
      if (mapObj[key]) {
        count += 1;
      }
    }
    return count;
  }

  function isKnownControllableCarId(carId) {
    if (typeof carId !== "number" || !Number.isFinite(carId)) {
      return false;
    }
    var key = String(carId);
    if (!Object.prototype.hasOwnProperty.call(controllableCarIds, key)) {
      return false;
    }
    return !!controllableCarIds[key] && !replayCarIds[key];
  }

  function buildControlState(selectedState) {
    var selectedCarId =
      selectedState && typeof selectedState.id === "number" && Number.isFinite(selectedState.id)
        ? selectedState.id
        : null;
    var preferredCarId =
      typeof preferredControlCarId === "number" && Number.isFinite(preferredControlCarId)
        ? preferredControlCarId
        : null;
    var activeCarId = preferredCarId;
    if (activeCarId === null && typeof lastControlSentCarId === "number" && Number.isFinite(lastControlSentCarId)) {
      activeCarId = lastControlSentCarId;
    }
    if (activeCarId === null && selectedCarId !== null && isKnownControllableCarId(selectedCarId)) {
      activeCarId = selectedCarId;
    }
    var controlReady = activeCarId !== null && isKnownControllableCarId(activeCarId);
    return {
      ready: controlReady,
      preferredCarId: preferredCarId,
      activeCarId: activeCarId,
      selectedCarId: selectedCarId,
      controllableCount: countTrueEntries(controllableCarIds),
      replayCount: countTrueEntries(replayCarIds),
    };
  }

  function proxiedApiUrl(rawUrl) {
    var url = String(rawUrl || "");
    if (url.indexOf("https://vps.kodub.com/") !== 0) {
      return url;
    }
    return "/__ga_proxy?url=" + encodeURIComponent(url);
  }

  function installApiProxyHooks() {
    if (window.__polytrackGaApiProxyInstalled) {
      return;
    }
    window.__polytrackGaApiProxyInstalled = true;

    try {
      var nativeFetch = window.fetch;
      if (typeof nativeFetch === "function") {
        window.fetch = function () {
          var args = Array.prototype.slice.call(arguments);
          if (args.length > 0) {
            var input = args[0];
            try {
              if (typeof input === "string") {
                args[0] = proxiedApiUrl(input);
              } else if (typeof Request === "function" && input instanceof Request) {
                var proxiedRequestUrl = proxiedApiUrl(input.url || "");
                if (proxiedRequestUrl !== input.url) {
                  args[0] = new Request(proxiedRequestUrl, input);
                }
              }
            } catch (err) {}
          }
          return nativeFetch.apply(this, args);
        };
      }
    } catch (err) {}

    try {
      var NativeXHR = window.XMLHttpRequest;
      if (NativeXHR && NativeXHR.prototype) {
        var nativeOpen = NativeXHR.prototype.open;
        if (typeof nativeOpen === "function") {
          NativeXHR.prototype.open = function () {
            var args = Array.prototype.slice.call(arguments);
            if (args.length >= 2) {
              try {
                args[1] = proxiedApiUrl(args[1]);
              } catch (err) {}
            }
            return nativeOpen.apply(this, args);
          };
        }
      }
    } catch (err) {}
  }

  installApiProxyHooks();

  function clampInt(value, minValue, maxValue, fallback) {
    var n = Number(value);
    if (!isFinite(n)) {
      return fallback;
    }
    n = Math.round(n);
    if (n < minValue) {
      return minValue;
    }
    if (n > maxValue) {
      return maxValue;
    }
    return n;
  }

  function normalizeText(value) {
    return String(value || "")
      .toLowerCase()
      .replace(/\s+/g, " ")
      .trim();
  }

  function trackProfileToButtonLabel(trackProfile) {
    var match = /^([a-z]+)(\d+)$/.exec(String(trackProfile || "").toLowerCase());
    if (!match) {
      return "Summer 1";
    }
    var season = match[1];
    var num = match[2];
    return season.charAt(0).toUpperCase() + season.slice(1) + " " + num;
  }

  AUTO_START_TRACK_LABEL = trackProfileToButtonLabel(TRACK_PROFILE);

  function round(value, digits) {
    if (typeof value !== "number" || !isFinite(value)) {
      return null;
    }
    var scale = Math.pow(10, digits);
    return Math.round(value * scale) / scale;
  }

  function safeArray(values) {
    return Array.isArray(values) ? values : [];
  }

  function sumNumbers(values) {
    var list = safeArray(values);
    var sum = 0;
    for (var i = 0; i < list.length; i += 1) {
      if (typeof list[i] === "number" && isFinite(list[i])) {
        sum += list[i];
      }
    }
    return sum;
  }

  function averageNumbers(values) {
    var list = safeArray(values);
    if (list.length === 0) {
      return null;
    }
    return sumNumbers(list) / list.length;
  }

  function countWheelContacts(wheelContact) {
    var list = safeArray(wheelContact);
    var contacts = 0;
    for (var i = 0; i < list.length; i += 1) {
      if (list[i] && typeof list[i] === "object") {
        contacts += 1;
      }
    }
    return contacts;
  }

  function yawFromQuaternion(quaternion) {
    if (!quaternion || typeof quaternion !== "object") {
      return null;
    }
    var x = quaternion.x;
    var y = quaternion.y;
    var z = quaternion.z;
    var w = quaternion.w;
    if (
      typeof x !== "number" ||
      typeof y !== "number" ||
      typeof z !== "number" ||
      typeof w !== "number"
    ) {
      return null;
    }

    var sinyCosp = 2 * (w * y + x * z);
    var cosyCosp = 1 - 2 * (y * y + z * z);
    return Math.atan2(sinyCosp, cosyCosp);
  }

  function extractControls(controls) {
    var source = controls && typeof controls === "object" ? controls : {};
    return {
      up: !!source.up,
      right: !!source.right,
      down: !!source.down,
      left: !!source.left,
      reset: !!source.reset,
    };
  }

  function normalizeControls(controls) {
    return extractControls(controls);
  }

  function controlsEqual(a, b) {
    if (!a || !b) {
      return false;
    }
    return (
      !!a.up === !!b.up &&
      !!a.right === !!b.right &&
      !!a.down === !!b.down &&
      !!a.left === !!b.left &&
      !!a.reset === !!b.reset
    );
  }

  function estimatePlanarVelocity(state) {
    var id = String(state.id);
    var frame = typeof state.frames === "number" ? state.frames : null;
    var position = state.position && typeof state.position === "object" ? state.position : null;
    if (frame === null || !position) {
      return {
        vx: null,
        vz: null,
        speed: null,
      };
    }

    var previousFrame = lastFrameByCarId[id];
    var previousPosition = lastPositionByCarId[id];

    lastFrameByCarId[id] = frame;
    lastPositionByCarId[id] = {
      x: position.x,
      y: position.y,
      z: position.z,
    };

    if (
      typeof previousFrame !== "number" ||
      !previousPosition ||
      typeof previousPosition.x !== "number" ||
      typeof previousPosition.z !== "number" ||
      typeof position.x !== "number" ||
      typeof position.z !== "number"
    ) {
      return {
        vx: null,
        vz: null,
        speed: null,
      };
    }

    var df = frame - previousFrame;
    if (df <= 0) {
      return {
        vx: null,
        vz: null,
        speed: null,
      };
    }

    var vx = (position.x - previousPosition.x) / df;
    var vz = (position.z - previousPosition.z) / df;
    var speed = Math.sqrt(vx * vx + vz * vz);
    return {
      vx: vx,
      vz: vz,
      speed: speed,
    };
  }

  function sanitizeStateCompact(state) {
    if (!state || typeof state !== "object") {
      return null;
    }

    var collisionImpulses = safeArray(state.collisionImpulses);
    var wheelSkidInfo = safeArray(state.wheelSkidInfo);
    var wheelSuspensionLength = safeArray(state.wheelSuspensionLength);
    var wheelSuspensionVelocity = safeArray(state.wheelSuspensionVelocity);
    var wheelContact = safeArray(state.wheelContact);

    var velocityEstimate = estimatePlanarVelocity(state);
    var contactCount = countWheelContacts(wheelContact);

    return {
      id: state.id,
      frames: state.frames,
      speedKmh: round(state.speedKmh, 2),
      hasStarted: !!state.hasStarted,
      finishFrames: state.finishFrames,
      nextCheckpointIndex: state.nextCheckpointIndex,
      hasCheckpointToRespawnAt: !!state.hasCheckpointToRespawnAt,
      position: {
        x: round(state.position && state.position.x, 3),
        y: round(state.position && state.position.y, 3),
        z: round(state.position && state.position.z, 3),
      },
      yawRad: round(yawFromQuaternion(state.quaternion), 4),
      controls: extractControls(state.controls),
      collisions: {
        impulseSum: round(sumNumbers(collisionImpulses), 3),
      },
      wheels: {
        contactCount: contactCount,
        skidAverage: round(averageNumbers(wheelSkidInfo), 4),
        suspensionLengthAverage: round(averageNumbers(wheelSuspensionLength), 4),
        suspensionVelocityAverage: round(averageNumbers(wheelSuspensionVelocity), 4),
      },
      derived: {
        planarVxPerFrame: round(velocityEstimate.vx, 5),
        planarVzPerFrame: round(velocityEstimate.vz, 5),
        planarSpeedPerFrame: round(velocityEstimate.speed, 5),
        airborne: contactCount < 4,
      },
    };
  }

  function sanitizeStateFull(state) {
    if (!state || typeof state !== "object") {
      return null;
    }

    var collisionImpulses = safeArray(state.collisionImpulses);
    var wheelSkidInfo = safeArray(state.wheelSkidInfo);
    var wheelSuspensionLength = safeArray(state.wheelSuspensionLength);
    var wheelSuspensionVelocity = safeArray(state.wheelSuspensionVelocity);
    var wheelContact = safeArray(state.wheelContact);

    var velocityEstimate = estimatePlanarVelocity(state);
    var contactCount = countWheelContacts(wheelContact);

    return {
      id: state.id,
      frames: state.frames,
      speedKmh: round(state.speedKmh, 2),
      hasStarted: !!state.hasStarted,
      finishFrames: state.finishFrames,
      nextCheckpointIndex: state.nextCheckpointIndex,
      hasCheckpointToRespawnAt: !!state.hasCheckpointToRespawnAt,
      position: {
        x: round(state.position && state.position.x, 3),
        y: round(state.position && state.position.y, 3),
        z: round(state.position && state.position.z, 3),
      },
      quaternion: {
        x: round(state.quaternion && state.quaternion.x, 4),
        y: round(state.quaternion && state.quaternion.y, 4),
        z: round(state.quaternion && state.quaternion.z, 4),
        w: round(state.quaternion && state.quaternion.w, 4),
      },
      yawRad: round(yawFromQuaternion(state.quaternion), 4),
      controls: extractControls(state.controls),
      collisions: {
        impulseSum: round(sumNumbers(collisionImpulses), 3),
      },
      wheels: {
        contactCount: contactCount,
        skidInfo: wheelSkidInfo.map(function (value) {
          return round(value, 4);
        }),
        skidAverage: round(averageNumbers(wheelSkidInfo), 4),
        suspensionLength: wheelSuspensionLength.map(function (value) {
          return round(value, 4);
        }),
        suspensionLengthAverage: round(averageNumbers(wheelSuspensionLength), 4),
        suspensionVelocity: wheelSuspensionVelocity.map(function (value) {
          return round(value, 4);
        }),
        suspensionVelocityAverage: round(averageNumbers(wheelSuspensionVelocity), 4),
      },
      derived: {
        planarVxPerFrame: round(velocityEstimate.vx, 5),
        planarVzPerFrame: round(velocityEstimate.vz, 5),
        planarSpeedPerFrame: round(velocityEstimate.speed, 5),
        airborne: contactCount < 4,
      },
    };
  }

  function sanitizeState(state) {
    if (runtimeConfig.detailLevel === "compact") {
      return sanitizeStateCompact(state);
    }
    return sanitizeStateFull(state);
  }

  function isMapState(state) {
    if (!state || typeof state !== "object") {
      return false;
    }
    if (typeof state.frames === "number" && state.frames > 0) {
      return true;
    }
    if (typeof state.speedKmh === "number" && state.speedKmh > 0.1) {
      return true;
    }
    if (state.hasStarted) {
      return true;
    }
    if (typeof state.nextCheckpointIndex === "number" && state.nextCheckpointIndex > 0) {
      return true;
    }
    if (state.finishFrames !== null && state.finishFrames !== undefined) {
      return true;
    }
    return false;
  }

  function publish(message, options) {
    var opts = options || {};

    if (telemetryChannel) {
      telemetryChannel.postMessage(message);
    }

    if (opts.echoToControlChannel && controlChannel) {
      controlChannel.postMessage(message);
    }

    if (opts.persistStorage === false) {
      return;
    }

    if (message && message.type === "telemetry") {
      var now = Date.now();
      if (now - lastStorageTelemetryTick < STORAGE_TELEMETRY_MIN_INTERVAL_MS) {
        return;
      }
      lastStorageTelemetryTick = now;
    }

    try {
      storageSeq += 1;
      localStorage.setItem(
        STORAGE_KEY,
        JSON.stringify({
          seq: storageSeq,
          message: message,
        })
      );
    } catch (err) {
      // localStorage can fail in privacy-restricted contexts; ignore.
    }
  }

  function reportError(stage, err) {
    try {
      var payload = {
        stage: stage,
        message: err && err.message ? err.message : String(err),
        stack: err && err.stack ? String(err.stack) : null,
        sentAt: Date.now(),
      };
      localStorage.setItem(ERROR_KEY, JSON.stringify(payload));
      window.__polytrackGaTelemetryBridgeError = payload;
    } catch (ignored) {
      // Ignore persistent logging failures.
    }
  }

  function pushStatus(active, reason) {
    publish(
      {
        type: "status",
        runId: RUN_ID,
        trackProfile: TRACK_PROFILE,
        active: !!active,
        reason: reason,
        sessionId: sessionId,
        sentAt: Date.now(),
      },
      { persistStorage: true }
    );
    lastStatusTick = Date.now();
  }

  function runAutoStartStep(now) {
    if (!AUTO_START_ENABLED || autoStartDone) {
      return;
    }
    if (sessionActive) {
      autoStartDone = true;
      return;
    }
    if (now - autoStartStartTick > 120000) {
      autoStartDone = true;
      pushStatus(false, "auto-start-timeout");
      return;
    }
    if (now - autoStartLastTick < 550) {
      return;
    }
    autoStartLastTick = now;

    function isVisibleButton(button) {
      if (!button || !button.isConnected) {
        return false;
      }
      var style = window.getComputedStyle(button);
      if (!style || style.display === "none" || style.visibility === "hidden") {
        return false;
      }
      var rect = button.getBoundingClientRect();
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
      var out = [];
      var seen = [];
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
        var button = candidates[i];
        if (!isVisibleButton(button)) {
          continue;
        }
        var text = normalizeText(button.textContent || "");
        if (!text) {
          continue;
        }
        if (!predicate(text, button)) {
          continue;
        }
        try {
          button.click();
          return text;
        } catch (err) {}
      }
      return null;
    }

    var actions = [];
    var target = normalizeText(AUTO_START_TRACK_LABEL);
    var candidates = allCandidates();
    var uiTexts = [];
    for (var u = 0; u < candidates.length; u += 1) {
      var text = normalizeText(candidates[u] && candidates[u].textContent);
      if (text && uiTexts.indexOf(text) < 0) {
        uiTexts.push(text);
      }
    }
    var leaderboardButtons = [];
    for (var lb = 0; lb < candidates.length; lb += 1) {
      var candidate = candidates[lb];
      if (!isVisibleButton(candidate)) {
        continue;
      }
      if (normalizeText(candidate.className || "").indexOf("button main") >= 0) {
        leaderboardButtons.push(candidate);
      }
    }
    var selectedOpponents = 0;
    var opponentSelectionChanged = false;
    for (var so = 0; so < leaderboardButtons.length; so += 1) {
      if (normalizeText(leaderboardButtons[so].className || "").indexOf("selected") >= 0) {
        selectedOpponents += 1;
      }
    }
    if (leaderboardButtons.length > 0 && selectedOpponents < 3) {
      for (var pick = 0; pick < leaderboardButtons.length && selectedOpponents < 3; pick += 1) {
        var entry = leaderboardButtons[pick];
        if (normalizeText(entry.className || "").indexOf("selected") >= 0) {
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
      if (!isVisibleButton(watchCandidate)) {
        continue;
      }
      var watchText = normalizeText(watchCandidate.textContent || "");
      var watchClass = normalizeText(watchCandidate.className || "");
      if (watchClass.indexOf("button watch") >= 0) {
        hasWatchButton = true;
      }
      if (watchText === "play" && watchClass.indexOf("button play") >= 0) {
        hasPlayButton = true;
      }
    }

    var canPressPlay = !(leaderboardButtons.length > 0 && selectedOpponents <= 0);
    if (opponentSelectionChanged) {
      // Let selection state settle one cycle before pressing play.
      canPressPlay = false;
    }
    if (hasWatchButton && hasPlayButton && leaderboardButtons.length === 0) {
      // Track detail/replay UI still initializing opponents.
      canPressPlay = false;
    }
    var hasWatchExit = uiTexts.indexOf("watch") >= 0 && uiTexts.indexOf("exit") >= 0;
    if (hasWatchExit) {
      canPressPlay = false;
    }
    autoStartWatchExitCycles = hasWatchExit ? autoStartWatchExitCycles + 1 : 0;

    if (hasWatchExit && autoStartWatchExitCycles >= 6) {
      var exitAction = clickFirst(function (text) {
        return text === "exit" || text === "back" || text === "quit";
      }, candidates);
      if (exitAction) {
        actions.push("exit:" + exitAction);
      } else if (autoStartWatchExitCycles >= 12 && now - autoStartLastEscapeTick >= 2200) {
        autoStartLastEscapeTick = now;
        try {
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
          actions.push("key:escape");
        } catch (err) {}
      }
    }

    var modalAction = clickFirst(function (text) {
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
    }

    var officialTracks = clickFirst(function (text) {
      return text.indexOf("official tracks") >= 0;
    }, candidates);
    if (officialTracks) {
      actions.push("official:" + officialTracks);
    }

    var selectTrack = clickFirst(function (text) {
      return text === target || text.indexOf(target) >= 0;
    }, candidates);
    if (selectTrack) {
      actions.push("track:" + selectTrack);
    }

    var classPlay = canPressPlay
      ? clickFirst(function (text, button) {
          var cls = normalizeText(button.className || "");
          return text === "play" && cls.indexOf("play") >= 0;
        }, candidates)
      : null;
    if (classPlay) {
      actions.push("play-class:" + classPlay);
    }

    var playMain = canPressPlay
      ? clickFirst(function (text) {
          return text === "play";
        }, candidates)
      : null;
    if (playMain) {
      actions.push("play-main:" + playMain);
    }

    if (actions.length > 0) {
      autoStartLastAction = actions[actions.length - 1];
      if (now - lastStatusTick > 1400) {
        pushStatus(false, "auto-start-" + autoStartLastAction.slice(0, 28));
      }
    }
  }

  function pushBridgeConfig(reason) {
    var controlState = buildControlState(null);
    publish(
      {
        type: "bridge-config",
        runId: RUN_ID,
        trackProfile: TRACK_PROFILE,
        reason: reason || "update",
        config: {
          emitIntervalMs: runtimeConfig.emitIntervalMs,
          detailLevel: runtimeConfig.detailLevel,
          controlMinIntervalMs: runtimeConfig.controlMinIntervalMs,
        },
        control: {
          overrideActive: !!controlOverride,
          overrideCarId: controlOverrideCarId,
          resetPulsePending: pendingResetPulse,
          ready: controlState.ready,
          preferredCarId: controlState.preferredCarId,
          activeCarId: controlState.activeCarId,
          selectedCarId: controlState.selectedCarId,
          controllableCount: controlState.controllableCount,
          replayCount: controlState.replayCount,
        },
        sessionId: sessionId,
        sentAt: Date.now(),
      },
      { persistStorage: false, echoToControlChannel: true }
    );
  }

  function shouldEmitTelemetry(now) {
    return now - lastTelemetryEmitTick >= runtimeConfig.emitIntervalMs;
  }

  function refreshListenerPresence(now) {
    var timestamp = 0;
    try {
      var raw = localStorage.getItem(LISTENER_KEY);
      if (raw) {
        timestamp = Number(raw) || 0;
      }
    } catch (err) {
      timestamp = 0;
    }
    var latest = Math.max(timestamp, lastListenerPingTick);
    hasActiveListener = latest > 0 && now - latest <= LISTENER_TTL_MS;
  }

  function hasAnyPressedControl(controls) {
    if (!controls) {
      return false;
    }
    return !!controls.up || !!controls.right || !!controls.down || !!controls.left || !!controls.reset;
  }

  function clearControlOverride(sendNeutral) {
    if (
      sendNeutral &&
      activeSimulationWorker &&
      typeof lastControlSentCarId === "number" &&
      hasAnyPressedControl(lastControlSentState)
    ) {
      try {
        activeSimulationWorker.postMessage({
          messageType: SIM_MESSAGE_TYPE_CONTROL_CAR,
          carId: lastControlSentCarId,
          up: false,
          right: false,
          down: false,
          left: false,
          reset: false,
        });
      } catch (err) {
        reportError("clear-neutral-control", err);
      }
    }

    controlOverride = null;
    controlOverrideExpiryTick = 0;
    controlOverrideCarId = null;
    pendingResetPulse = false;
    lastControlSentState = {
      up: false,
      right: false,
      down: false,
      left: false,
      reset: false,
    };
  }

  function applyTelemetryProfile(data) {
    if (!data || typeof data !== "object") {
      return;
    }

    if (Object.prototype.hasOwnProperty.call(data, "emitIntervalMs")) {
      runtimeConfig.emitIntervalMs = clampInt(
        data.emitIntervalMs,
        MIN_TELEMETRY_EMIT_INTERVAL_MS,
        MAX_TELEMETRY_EMIT_INTERVAL_MS,
        runtimeConfig.emitIntervalMs
      );
    }

    if (typeof data.detailLevel === "string") {
      if (data.detailLevel === "full" || data.detailLevel === "compact") {
        runtimeConfig.detailLevel = data.detailLevel;
      }
    }

    if (Object.prototype.hasOwnProperty.call(data, "controlMinIntervalMs")) {
      runtimeConfig.controlMinIntervalMs = clampInt(
        data.controlMinIntervalMs,
        MIN_CONTROL_MIN_INTERVAL_MS,
        MAX_CONTROL_MIN_INTERVAL_MS,
        runtimeConfig.controlMinIntervalMs
      );
    }
  }

  function handleControlCommand(data) {
    if (!data || typeof data !== "object") {
      return;
    }

    if (data.type === "listener-ping") {
      lastListenerPingTick = Date.now();
      return;
    }

    if (data.type === "set-telemetry-profile") {
      applyTelemetryProfile(data);
      pushBridgeConfig("profile-updated");
      return;
    }

    if (data.type === "set-controls") {
      controlOverride = normalizeControls(data.controls);
      controlOverrideExpiryTick =
        Date.now() +
        clampInt(data.ttlMs, MIN_CONTROL_TTL_MS, MAX_CONTROL_TTL_MS, DEFAULT_CONTROL_TTL_MS);
      controlOverrideCarId = typeof data.carId === "number" ? data.carId : null;
      pendingResetPulse = false;
      return;
    }

    if (data.type === "pulse-reset") {
      clearControlOverride(true);
      pendingResetPulse = true;
      controlOverride = {
        up: false,
        right: false,
        down: false,
        left: false,
        reset: true,
      };
      controlOverrideExpiryTick =
        Date.now() +
        clampInt(data.ttlMs, MIN_CONTROL_TTL_MS, MAX_CONTROL_TTL_MS, 120);
      controlOverrideCarId = typeof data.carId === "number" ? data.carId : null;
      return;
    }

    if (data.type === "clear-controls") {
      clearControlOverride(true);
      return;
    }

    if (data.type === "request-bridge-info") {
      pushBridgeConfig("info-request");
      return;
    }

    if (data.type === "ensure-control") {
      maybeSpawnControllableCar(Date.now());
    }
  }

  function applyControlOverride(now, selectedState, rawStates) {
    if (!activeSimulationWorker || !selectedState || typeof selectedState.id !== "number") {
      return;
    }

    if (!controlOverride) {
      return;
    }

    if (now > controlOverrideExpiryTick) {
      clearControlOverride(true);
      return;
    }

    var controls = controlOverride;
    var carId = null;
    if (typeof controlOverrideCarId === "number") {
      carId = controlOverrideCarId;
    } else if (typeof preferredControlCarId === "number") {
      carId = preferredControlCarId;
    } else {
      for (var knownId in controllableCarIds) {
        if (!Object.prototype.hasOwnProperty.call(controllableCarIds, knownId)) {
          continue;
        }
        if (!controllableCarIds[knownId]) {
          continue;
        }
        var parsed = Number(knownId);
        if (Number.isFinite(parsed)) {
          carId = parsed;
          break;
        }
      }
    }
    if (carId === null) {
      maybeSpawnControllableCar(now);
      if (typeof preferredControlCarId === "number") {
        carId = preferredControlCarId;
      }
    }
    if (carId === null) {
      if (Array.isArray(rawStates) && rawStates.length <= 1) {
        // Single-car fallback remains safe.
        carId = selectedState.id;
      } else {
        // Multi-car session without known controllable id: avoid sending unsafe controls.
        return;
      }
    }

    if (
      typeof carId !== "number" ||
      !Number.isFinite(carId) ||
      (Object.prototype.hasOwnProperty.call(replayCarIds, String(carId)) && replayCarIds[String(carId)])
    ) {
      return;
    }

    if (
      typeof preferredControlCarId !== "number" &&
      Object.prototype.hasOwnProperty.call(controllableCarIds, String(carId))
    ) {
      preferredControlCarId = carId;
    }

    if (
      now - lastControlSentTick < runtimeConfig.controlMinIntervalMs &&
      carId === lastControlSentCarId &&
      controlsEqual(controls, lastControlSentState)
    ) {
      return;
    }

    try {
      activeSimulationWorker.postMessage({
        messageType: SIM_MESSAGE_TYPE_CONTROL_CAR,
        carId: carId,
        up: !!controls.up,
        right: !!controls.right,
        down: !!controls.down,
        left: !!controls.left,
        reset: !!controls.reset,
      });
      lastControlSentTick = now;
      lastControlSentCarId = carId;
      lastControlSentState = {
        up: !!controls.up,
        right: !!controls.right,
        down: !!controls.down,
        left: !!controls.left,
        reset: !!controls.reset,
      };

      if (pendingResetPulse) {
        pendingResetPulse = false;
        clearControlOverride(true);
      }
    } catch (err) {
      var text = String((err && err.message) || err || "");
      if (text.toLowerCase().indexOf("uncontrollable") >= 0) {
        if (typeof carId === "number" && Number.isFinite(carId)) {
          controllableCarIds[String(carId)] = false;
          replayCarIds[String(carId)] = true;
        }
        preferredControlCarId = null;
      }
      reportError("control-postMessage", err);
    }
  }

  function maybeSpawnControllableCar(now) {
    if (!activeSimulationWorker || !lastCreateCarTemplate) {
      return;
    }
    if (typeof preferredControlCarId === "number") {
      return;
    }
    if (spawnedControlCarId !== null && controllableCarIds[String(spawnedControlCarId)]) {
      preferredControlCarId = spawnedControlCarId;
      return;
    }
    if (now - lastSpawnAttemptTick < 2500) {
      return;
    }
    lastSpawnAttemptTick = now;

    var nextId = Math.max(knownCarIdMax + 1, 32);
    if (!Number.isFinite(nextId)) {
      nextId = 32;
    }

    var payload = {
      messageType: SIM_MESSAGE_TYPE_CREATE_CAR,
      carId: nextId,
      mountainVertices: lastCreateCarTemplate.mountainVertices,
      mountainOffset: lastCreateCarTemplate.mountainOffset,
      trackData: lastCreateCarTemplate.trackData,
      carCollisionShapeVertices: lastCreateCarTemplate.carCollisionShapeVertices,
      carMassOffset: lastCreateCarTemplate.carMassOffset,
      carRecording: null,
    };

    try {
      var realtime = true;
      if (workerRealtimeHint) {
        var hint = workerRealtimeHint.get(activeSimulationWorker);
        if (typeof hint === "boolean") {
          realtime = hint;
        }
      }
      var startPayload = {
        messageType: SIM_MESSAGE_TYPE_START_CAR,
        carId: nextId,
      };
      if (!realtime) {
        startPayload.targetSimulationTimeFrames = 999999999;
      }
      activeSimulationWorker.postMessage(payload);
      activeSimulationWorker.postMessage(startPayload);
      controllableCarIds[String(nextId)] = true;
      replayCarIds[String(nextId)] = false;
      preferredControlCarId = nextId;
      spawnedControlCarId = nextId;
      knownCarIdMax = Math.max(knownCarIdMax, nextId);
      pushStatus(false, "spawned-controllable-car");
    } catch (err) {
      reportError("spawn-controllable-car", err);
    }
  }

  function processWorkerMessage(data) {
    if (!data || typeof data !== "object" || !Array.isArray(data.carStates)) {
      return;
    }

    var rawStates = data.carStates;
    if (rawStates.length === 0) {
      return;
    }

    var selectedState = null;
    var selectedFrame = -1;
    var selectedIsActive = false;
    var activeNow = false;
    var preferredState = null;

    if (typeof preferredControlCarId === "number") {
      for (var j = 0; j < rawStates.length; j += 1) {
        var maybePreferred = rawStates[j];
        if (!maybePreferred || typeof maybePreferred !== "object") {
          continue;
        }
        if (typeof maybePreferred.id === "number" && maybePreferred.id === preferredControlCarId) {
          preferredState = maybePreferred;
          break;
        }
      }
    }

    if (!preferredState) {
      for (var knownId in controllableCarIds) {
        if (!Object.prototype.hasOwnProperty.call(controllableCarIds, knownId)) {
          continue;
        }
        if (!controllableCarIds[knownId]) {
          continue;
        }
        var parsedKnownId = Number(knownId);
        if (!Number.isFinite(parsedKnownId)) {
          continue;
        }
        for (var jj = 0; jj < rawStates.length; jj += 1) {
          var maybeKnown = rawStates[jj];
          if (!maybeKnown || typeof maybeKnown !== "object") {
            continue;
          }
          if (typeof maybeKnown.id === "number" && maybeKnown.id === parsedKnownId) {
            preferredState = maybeKnown;
            preferredControlCarId = parsedKnownId;
            break;
          }
        }
        if (preferredState) {
          break;
        }
      }
    }

    for (var i = 0; i < rawStates.length; i += 1) {
      var current = rawStates[i];
      if (!current || typeof current !== "object") {
        continue;
      }

      var currentIsActive = isMapState(current);
      if (currentIsActive) {
        activeNow = true;
      }

      var frame = typeof current.frames === "number" ? current.frames : -1;

      if (!selectedState) {
        selectedState = current;
        selectedFrame = frame;
        selectedIsActive = currentIsActive;
        continue;
      }

      if (currentIsActive && !selectedIsActive) {
        selectedState = current;
        selectedFrame = frame;
        selectedIsActive = true;
        continue;
      }

      if (currentIsActive === selectedIsActive && frame > selectedFrame) {
        selectedState = current;
        selectedFrame = frame;
      }
    }

    if (preferredState) {
      selectedState = preferredState;
      selectedFrame = typeof preferredState.frames === "number" ? preferredState.frames : -1;
      selectedIsActive = isMapState(preferredState);
    }

    if (!selectedState) {
      return;
    }

    var now = Date.now();

    // Apply trainer controls regardless of whether telemetry consumer is active.
    applyControlOverride(now, selectedState, rawStates);

    if (activeNow) {
      lastActiveTick = now;
      if (!sessionActive) {
        sessionActive = true;
        sessionId += 1;
        pushStatus(true, "map-opened");
      }
      if (AUTO_START_ENABLED && !autoStartDone) {
        autoStartDone = true;
        autoStartLastAction = "map-opened";
      }
    }

    if (!hasActiveListener) {
      return;
    }

    if (activeNow) {
      if (shouldEmitTelemetry(now)) {
        var sanitized = sanitizeState(selectedState);
        if (!sanitized) {
          return;
        }
        var controlState = buildControlState(selectedState);

        publish(
          {
            type: "telemetry",
            runId: RUN_ID,
            trackProfile: TRACK_PROFILE,
            active: true,
            sessionId: sessionId,
            detailLevel: runtimeConfig.detailLevel,
            sentAt: now,
            cars: [sanitized],
            controlReady: controlState.ready,
            controlCarId: controlState.activeCarId,
            preferredControlCarId: controlState.preferredCarId,
            selectedCarId: controlState.selectedCarId,
            controllableCount: controlState.controllableCount,
            replayCount: controlState.replayCount,
          },
          { persistStorage: !telemetryChannel }
        );
        lastTelemetryEmitTick = now;
      }
    }
  }

  function attachToWorker(worker) {
    if (!worker || typeof worker.addEventListener !== "function") {
      return;
    }

    if (hookSet) {
      if (hookSet.has(worker)) {
        return;
      }
      hookSet.add(worker);
    } else {
      if (worker[HOOK_FLAG]) {
        return;
      }
      worker[HOOK_FLAG] = true;
    }

    worker.addEventListener("message", function (event) {
      var data = event && event.data;
      if (data && typeof data === "object" && Array.isArray(data.carStates)) {
        var mayUseWorker = true;
        if (workerRealtimeHint) {
          var realtimeHint = workerRealtimeHint.get(worker);
          if (typeof realtimeHint === "boolean") {
            mayUseWorker = realtimeHint;
          }
        }
        if (mayUseWorker) {
          activeSimulationWorker = worker;
        }
      }
      processWorkerMessage(data);
    });
  }

  var NativeWorker = window.Worker;
  if (typeof NativeWorker !== "function") {
    pushStatus(false, "worker-api-unavailable");
    return;
  }

  // Publish immediate heartbeat so diagnostics can confirm bridge startup.
  pushStatus(false, "bridge-loaded");
  pushBridgeConfig("bridge-loaded");

  try {
    var nativeAddEventListener = NativeWorker.prototype.addEventListener;
    if (typeof nativeAddEventListener === "function") {
      var patchedAddEventListener = function (type, listener, options) {
        if (type === "message") {
          attachToWorker(this);
        }
        return nativeAddEventListener.call(this, type, listener, options);
      };

      try {
        Object.defineProperty(NativeWorker.prototype, "addEventListener", {
          configurable: true,
          writable: true,
          value: patchedAddEventListener,
        });
      } catch (err) {
        NativeWorker.prototype.addEventListener = patchedAddEventListener;
      }
    }
  } catch (err) {
    reportError("patch-addEventListener", err);
  }

  try {
    var nativePostMessage = NativeWorker.prototype.postMessage;
    if (typeof nativePostMessage === "function") {
      var patchedPostMessage = function (message) {
        if (
          message &&
          typeof message === "object" &&
          Object.prototype.hasOwnProperty.call(message, "messageType")
        ) {
          var messageType = Number(message.messageType);
          attachToWorker(this);
          if (messageType === 0 && workerRealtimeHint && typeof message.isRealtime === "boolean") {
            workerRealtimeHint.set(this, !!message.isRealtime);
            if (message.isRealtime) {
              activeSimulationWorker = this;
            }
          }
          if (messageType === SIM_MESSAGE_TYPE_CREATE_CAR && typeof message.carId === "number") {
            var createIdKey = String(message.carId);
            knownCarIdMax = Math.max(knownCarIdMax, message.carId);
            var hasRecordingKey = Object.prototype.hasOwnProperty.call(message, "carRecording");
            var hasReplayRecording = hasRecordingKey && message.carRecording !== null;
            var maybeTemplate = {
              mountainVertices: message.mountainVertices,
              mountainOffset: message.mountainOffset,
              trackData: message.trackData,
              carCollisionShapeVertices: message.carCollisionShapeVertices,
              carMassOffset: message.carMassOffset,
            };
            if (
              maybeTemplate &&
              maybeTemplate.mountainVertices &&
              maybeTemplate.mountainOffset &&
              maybeTemplate.trackData &&
              maybeTemplate.carCollisionShapeVertices &&
              maybeTemplate.carMassOffset
            ) {
              lastCreateCarTemplate = maybeTemplate;
            }
            if (hasReplayRecording) {
              replayCarIds[createIdKey] = true;
              if (!Object.prototype.hasOwnProperty.call(controllableCarIds, createIdKey)) {
                controllableCarIds[createIdKey] = false;
              }
            } else {
              controllableCarIds[createIdKey] = true;
              replayCarIds[createIdKey] = false;
              preferredControlCarId = message.carId;
            }
          } else if (messageType === SIM_MESSAGE_TYPE_START_CAR && typeof message.carId === "number") {
            var startIdKey = String(message.carId);
            var targetFrames = Number(message.targetSimulationTimeFrames);
            if (Number.isFinite(targetFrames) && targetFrames >= 0) {
              // Timed start frames are replay/ghost runs, not the controllable player.
              replayCarIds[startIdKey] = true;
              controllableCarIds[startIdKey] = false;
              if (preferredControlCarId === message.carId) {
                preferredControlCarId = null;
              }
            }
          } else if (messageType === SIM_MESSAGE_TYPE_DELETE_CAR && typeof message.carId === "number") {
            var deleteIdKey = String(message.carId);
            delete replayCarIds[deleteIdKey];
            delete controllableCarIds[deleteIdKey];
            if (spawnedControlCarId === message.carId) {
              spawnedControlCarId = null;
            }
            if (preferredControlCarId === message.carId) {
              preferredControlCarId = null;
            }
          }
          if (
            messageType === SIM_MESSAGE_TYPE_CONTROL_CAR &&
            typeof message.carId === "number"
          ) {
            preferredControlCarId = message.carId;
            controllableCarIds[String(message.carId)] = true;
            replayCarIds[String(message.carId)] = false;
          }
        }
        return nativePostMessage.apply(this, arguments);
      };

      try {
        Object.defineProperty(NativeWorker.prototype, "postMessage", {
          configurable: true,
          writable: true,
          value: patchedPostMessage,
        });
      } catch (err) {
        NativeWorker.prototype.postMessage = patchedPostMessage;
      }
    }
  } catch (err) {
    reportError("patch-postMessage", err);
  }

  try {
    window.Worker = new Proxy(NativeWorker, {
      construct: function (target, args, newTarget) {
        var worker = Reflect.construct(target, args, newTarget);
        attachToWorker(worker);
        return worker;
      },
    });
  } catch (err) {
    reportError("patch-worker-constructor", err);
  }

  if (telemetryChannel) {
    telemetryChannel.onmessage = function (event) {
      handleControlCommand(event && event.data);
    };
  }

  if (controlChannel) {
    controlChannel.onmessage = function (event) {
      handleControlCommand(event && event.data);
    };
  }

  setInterval(function () {
    var now = Date.now();
    runAutoStartStep(now);

    refreshListenerPresence(now);

    if (sessionActive && now - lastActiveTick > INACTIVE_TIMEOUT_MS) {
      sessionActive = false;
      pushStatus(false, "menu-or-paused");
    }

    if (now - lastStatusTick > STATUS_HEARTBEAT_MS) {
      pushStatus(sessionActive, sessionActive ? "map-active" : "waiting-for-map");
    }
  }, STATUS_INTERVAL_MS);

  pushStatus(false, "waiting-for-map");
})();
