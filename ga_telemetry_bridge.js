/* PolyTrack GA telemetry bridge.
 * Hooks simulation worker updates and publishes a compact GA feature stream.
 * Transport: BroadcastChannel + localStorage fallback for cross-window reliability.
 */
(function () {
  "use strict";

  var CHANNEL_NAME = "polytrack_ga_telemetry_v1";
  var STORAGE_KEY = "polytrack_ga_telemetry_latest_v1";
  var ERROR_KEY = "polytrack_ga_telemetry_error_v1";
  var LISTENER_KEY = "polytrack_ga_telemetry_listener_v1";
  var STATUS_INTERVAL_MS = 700;
  var STATUS_HEARTBEAT_MS = 1800;
  var INACTIVE_TIMEOUT_MS = 2000;
  var LISTENER_TTL_MS = 5000;
  var TELEMETRY_EMIT_INTERVAL_MS = 250;
  var STORAGE_TELEMETRY_MIN_INTERVAL_MS = 1200;

  var channel = null;
  try {
    channel = new BroadcastChannel(CHANNEL_NAME);
  } catch (err) {
    channel = null;
  }

  var storageSeq = 0;
  var sessionId = 0;
  var sessionActive = false;
  var lastActiveTick = 0;
  var lastStatusTick = 0;
  var lastTelemetryEmitTick = 0;
  var lastStorageTelemetryTick = 0;
  var lastListenerPingTick = 0;
  var hasActiveListener = false;

  var lastFrameByCarId = Object.create(null);
  var lastPositionByCarId = Object.create(null);

  var hookSet = typeof WeakSet === "function" ? new WeakSet() : null;
  var HOOK_FLAG = "__gaTelemetryHookedWorkerV1";
  window.__polytrackGaTelemetryBridgeLoaded = true;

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
    // Standard yaw extraction from quaternion.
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

  function sanitizeState(state) {
    if (!state || typeof state !== "object") {
      return null;
    }

    var collisionImpulses = safeArray(state.collisionImpulses);
    var wheelSkidInfo = safeArray(state.wheelSkidInfo);
    var wheelSuspensionLength = safeArray(state.wheelSuspensionLength);
    var wheelSuspensionVelocity = safeArray(state.wheelSuspensionVelocity);
    var wheelContact = safeArray(state.wheelContact);
    var velocityEstimate = estimatePlanarVelocity(state);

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
        contactCount: countWheelContacts(wheelContact),
        skidInfo: wheelSkidInfo.map(function (v) {
          return round(v, 4);
        }),
        skidAverage: round(averageNumbers(wheelSkidInfo), 4),
        suspensionLength: wheelSuspensionLength.map(function (v) {
          return round(v, 4);
        }),
        suspensionLengthAverage: round(averageNumbers(wheelSuspensionLength), 4),
        suspensionVelocity: wheelSuspensionVelocity.map(function (v) {
          return round(v, 4);
        }),
        suspensionVelocityAverage: round(averageNumbers(wheelSuspensionVelocity), 4),
      },
      derived: {
        planarVxPerFrame: round(velocityEstimate.vx, 5),
        planarVzPerFrame: round(velocityEstimate.vz, 5),
        planarSpeedPerFrame: round(velocityEstimate.speed, 5),
        airborne: countWheelContacts(wheelContact) < 4,
      },
    };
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
    if (channel) {
      channel.postMessage(message);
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
        active: !!active,
        reason: reason,
        sessionId: sessionId,
        sentAt: Date.now(),
      },
      { persistStorage: true }
    );
    lastStatusTick = Date.now();
  }

  function shouldEmitTelemetry(now) {
    return now - lastTelemetryEmitTick >= TELEMETRY_EMIT_INTERVAL_MS;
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

  function processWorkerMessage(data) {
    if (!hasActiveListener) {
      return;
    }
    if (!data || typeof data !== "object" || !Array.isArray(data.carStates)) {
      return;
    }

    var rawStates = data.carStates;
    if (rawStates.length === 0) {
      return;
    }

    var selectedState = null;
    var activeNow = false;
    var selectedFrame = -1;
    for (var i = 0; i < rawStates.length; i += 1) {
      var current = rawStates[i];
      if (!current || typeof current !== "object") {
        continue;
      }
      var isActive = isMapState(current);
      if (isActive) {
        activeNow = true;
      }
      var frame = typeof current.frames === "number" ? current.frames : -1;
      if (!selectedState) {
        selectedState = current;
        selectedFrame = frame;
        continue;
      }
      // Prefer active states and newer frame indices.
      if (isActive && !isMapState(selectedState)) {
        selectedState = current;
        selectedFrame = frame;
        continue;
      }
      if (frame > selectedFrame) {
        selectedState = current;
        selectedFrame = frame;
      }
    }
    if (!selectedState) {
      return;
    }

    if (activeNow) {
      var now = Date.now();
      lastActiveTick = now;
      if (!sessionActive) {
        sessionActive = true;
        sessionId += 1;
        pushStatus(true, "map-opened");
      }

      if (shouldEmitTelemetry(now)) {
        var sanitized = sanitizeState(selectedState);
        if (!sanitized) {
          return;
        }
        publish(
          {
            type: "telemetry",
            active: true,
            sessionId: sessionId,
            sentAt: now,
            cars: [sanitized],
          },
          { persistStorage: !channel }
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
      processWorkerMessage(event && event.data);
    });
  }

  var NativeWorker = window.Worker;
  if (typeof NativeWorker !== "function") {
    pushStatus(false, "worker-api-unavailable");
    return;
  }

  // Publish immediate heartbeat so diagnostics can confirm bridge startup.
  pushStatus(false, "bridge-loaded");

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
          attachToWorker(this);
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

  if (channel) {
    channel.onmessage = function (event) {
      var data = event && event.data;
      if (!data || typeof data !== "object") {
        return;
      }
      if (data.type === "listener-ping") {
        lastListenerPingTick = Date.now();
      }
    };
  }

  setInterval(function () {
    var now = Date.now();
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
