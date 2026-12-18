(() => {
  const routeListEl = document.getElementById("route-list");
  const refreshRoutesBtn = document.getElementById("refresh-routes-btn");
  const joinSection = document.getElementById("join-section");
  const podSection = document.getElementById("pod-section");
  const joinForm = document.getElementById("join-form");
  const joinBtn = document.getElementById("join-btn");
  const nameInput = document.getElementById("passenger-name");
  const phoneInput = document.getElementById("passenger-phone");
  const wsBadge = document.getElementById("ws-badge");
  const soundBtn = document.getElementById("sound-btn");

  const podTitle = document.getElementById("pod-title");
  const ttlCountdown = document.getElementById("ttl-countdown");
  const podStatusBadge = document.getElementById("pod-status-badge");
  const podRouteLabel = document.getElementById("pod-route-label");
  const podStepper = document.getElementById("pod-stepper");
  const seatCountText = document.getElementById("seat-count-text");
  const standardFareLabel = document.getElementById("standard-fare-label");
  const seatDotsEl = document.getElementById("seat-dots");
  const passengerChipsEl = document.getElementById("passenger-chips");
  const waitingActions = document.getElementById("waiting-actions");
  const dispatchEarlyBtn = document.getElementById("dispatch-early-btn");
  const copyInviteBtn = document.getElementById("copy-invite-btn");
  const leaveSeatBtn = document.getElementById("leave-seat-btn");
  const expiredBanner = document.getElementById("expired-banner");
  const dispatchBanner = document.getElementById("dispatch-banner");
  const customFarePrompt = document.getElementById("custom-fare-prompt");
  const customFareText = document.getElementById("custom-fare-text");
  const approveFareBtn = document.getElementById("approve-fare-btn");
  const declineFareBtn = document.getElementById("decline-fare-btn");
  const assignedPanel = document.getElementById("assigned-panel");
  const assignedBanner = document.getElementById("assigned-banner");
  const assignedPodId = document.getElementById("assigned-pod-id");
  const assignedAutoNumber = document.getElementById("assigned-auto-number");
  const assignedDriverName = document.getElementById("assigned-driver-name");
  const assignedDriverPhone = document.getElementById("assigned-driver-phone");
  const assignedFare = document.getElementById("assigned-fare");
  const assignedPin = document.getElementById("assigned-pin");
  const penaltyBanner = document.getElementById("penalty-banner");
  const penaltyAmount = document.getElementById("penalty-amount");
  const chatPanel = document.getElementById("chat-panel");
  const chatBox = document.getElementById("chat-box");
  const chatForm = document.getElementById("chat-form");
  const chatInput = document.getElementById("chat-input");
  const leavePodBtn = document.getElementById("leave-pod-btn");
  const toastEl = document.getElementById("toast");

  const STEP_ORDER = ["WAITING", "DISPATCHED", "ASSIGNED", "STARTED", "COMPLETED"];

  let selectedRouteId = null;
  let currentRideId = null;
  let currentRouteId = null;
  let currentRideCount = 0;
  let chatMessages = [];
  let myPassengerName = sessionStorage.getItem("metropod_passenger_name") || "";

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }
  let socket = null;
  let reconnectTimer = null;
  let ttlTimer = null;
  let fareApprovedLocally = false;
  let soundEnabled = localStorage.getItem("metropod_sound") !== "off";

  function getSessionToken() {
    let token = localStorage.getItem("metropod_session_token");
    if (!token) {
      token =
        typeof crypto !== "undefined" && crypto.randomUUID
          ? crypto.randomUUID()
          : `mp_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
      localStorage.setItem("metropod_session_token", token);
    }
    return token;
  }
  const sessionToken = getSessionToken();

  function updateSoundBtn() {
    soundBtn.textContent = soundEnabled ? "Sound: ON" : "Sound: OFF";
  }
  updateSoundBtn();

  soundBtn.addEventListener("click", () => {
    soundEnabled = !soundEnabled;
    localStorage.setItem("metropod_sound", soundEnabled ? "on" : "off");
    updateSoundBtn();
  });

  function playChime() {
    if (!soundEnabled) return;
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(660, ctx.currentTime);
      osc.frequency.setValueAtTime(880, ctx.currentTime + 0.12);
      gain.gain.setValueAtTime(0.12, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.35);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.36);
    } catch {}
  }

  function showToast(msg, type = "info") {
    toastEl.textContent = msg;
    toastEl.className = `toast ${type}`;
    setTimeout(() => {
      toastEl.classList.add("hidden");
    }, 3500);
  }

  function setWsBadge(state, label) {
    wsBadge.className = `badge ${state}`;
    wsBadge.innerHTML = `<span class="dot"></span>${label}`;
  }

  async function loadRoutes() {
    try {
      const res = await fetch("/api/routes");
      const routes = await res.json();
      routeListEl.innerHTML = "";
      if (!routes.length) {
        routeListEl.innerHTML = '<p class="muted">No active routes found.</p>';
        return;
      }

      const urlRouteId = parseInt(new URLSearchParams(location.search).get("route_id") || "", 10);
      if (!selectedRouteId) {
        const match = routes.find((r) => r.id === urlRouteId);
        selectedRouteId = match ? match.id : routes[0].id;
      }

      routes.forEach((route) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "route-option" + (route.id === selectedRouteId ? " selected" : "");
        btn.dataset.routeId = route.id;
        const waitingText =
          route.waiting_count > 0
            ? `${route.waiting_count}/${route.capacity} filled · ${route.capacity - route.waiting_count} left`
            : `Open ${route.capacity}-seat pod`;

        btn.innerHTML = `
          <div>
            <div class="route-title">${escapeHtml(route.from_location)} → ${escapeHtml(route.to_location)}</div>
            <div class="route-sub">${escapeHtml(waitingText)}</div>
          </div>
          <div class="fare-pill">₹${route.standard_seat_fare}/seat</div>
        `;
        btn.addEventListener("click", () => {
          document.querySelectorAll(".route-option").forEach((el) => el.classList.remove("selected"));
          btn.classList.add("selected");
          selectedRouteId = route.id;
        });
        routeListEl.appendChild(btn);
      });
      joinBtn.disabled = false;
    } catch {
      routeListEl.innerHTML = '<p class="muted">Failed to load routes.</p>';
      showToast("Could not load routes", "error");
    }
  }

  function updateStepper(status) {
    const activeIdx = STEP_ORDER.indexOf(status);
    podStepper.querySelectorAll(".step-pill").forEach((pill) => {
      const idx = STEP_ORDER.indexOf(pill.dataset.step);
      pill.classList.remove("active", "done");
      if (idx < activeIdx) {
        pill.classList.add("done");
      } else if (idx === activeIdx) {
        pill.classList.add(status === "COMPLETED" ? "done" : "active");
      }
    });
  }

  function stopTtlTimer() {
    if (ttlTimer) {
      clearInterval(ttlTimer);
      ttlTimer = null;
    }
    ttlCountdown.classList.add("hidden");
  }

  function startTtlTimer(expiresAt) {
    stopTtlTimer();
    if (!expiresAt) return;
    function tick() {
      const remaining = Math.max(0, expiresAt - Math.floor(Date.now() / 1000));
      const mins = String(Math.floor(remaining / 60)).padStart(2, "0");
      const secs = String(remaining % 60).padStart(2, "0");
      ttlCountdown.textContent = `TTL ${mins}:${secs}`;
      ttlCountdown.classList.remove("hidden");
      if (remaining <= 0) {
        stopTtlTimer();
      }
    }
    tick();
    ttlTimer = setInterval(tick, 1000);
  }

  function renderChat() {
    if (!chatMessages.length) {
      chatBox.innerHTML =
        '<p class="muted" style="font-size: 0.82rem;">No messages yet. Coordinate gate &amp; pickup here.</p>';
      return;
    }
    chatBox.innerHTML = "";
    chatMessages.forEach((m) => {
      const div = document.createElement("div");
      div.className = `chat-msg ${m.sender_role === "driver" ? "driver" : "passenger"}`;
      const roleTag = m.sender_role === "driver" ? "Driver" : "Passenger";
      div.innerHTML = `
        <div class="chat-meta">
          <strong>${escapeHtml(m.sender_name)} (${roleTag})</strong>
        </div>
        <div>${escapeHtml(m.message)}</div>
      `;
      chatBox.appendChild(div);
    });
    chatBox.scrollTop = chatBox.scrollHeight;
  }

  function renderRideState(ride) {
    currentRideId = ride.ride_id;
    currentRouteId = ride.route_id;
    currentRideCount = ride.current_count;
    if (Array.isArray(ride.messages)) {
      chatMessages = ride.messages;
      renderChat();
    }
    if (ride.status === "EXPIRED") {
      sessionStorage.removeItem("metropod_ride_id");
    } else {
      sessionStorage.setItem("metropod_ride_id", String(ride.ride_id));
    }

    joinSection.classList.add("hidden");
    podSection.classList.remove("hidden");

    podTitle.textContent = `Pod #${ride.ride_id}`;
    podRouteLabel.textContent = `${ride.from_location} → ${ride.to_location}`;
    seatCountText.textContent = `${ride.current_count} / ${ride.capacity}`;
    standardFareLabel.textContent = `₹${ride.standard_fare_per_seat} / seat`;

    podStatusBadge.textContent = ride.status;
    podStatusBadge.className =
      ride.status === "ASSIGNED" || ride.status === "STARTED" || ride.status === "COMPLETED"
        ? "badge online"
        : ride.status === "EXPIRED"
        ? "badge offline"
        : ride.status === "DISPATCHED"
        ? "badge waiting"
        : "badge";

    updateStepper(ride.status);

    if (ride.penalty_due && ride.penalty_due > 0) {
      penaltyAmount.textContent = ride.penalty_due;
      penaltyBanner.classList.remove("hidden");
    } else if (ride.status === "STARTED" || ride.status === "COMPLETED") {
      penaltyBanner.classList.add("hidden");
    }

    if (ride.status === "WAITING" && ride.expires_at) {
      startTtlTimer(ride.expires_at);
    } else {
      stopTtlTimer();
    }

    const slots = seatDotsEl.querySelectorAll(".seat-slot");
    slots.forEach((slot, i) => {
      slot.classList.toggle("hidden", i >= ride.capacity);
      slot.classList.toggle("filled", i < ride.current_count);
    });

    passengerChipsEl.innerHTML = "";
    (ride.passengers || []).forEach((name, idx) => {
      const chip = document.createElement("span");
      chip.className = "chip";
      chip.textContent = `${idx + 1}. ${name}`;
      passengerChipsEl.appendChild(chip);
    });

    waitingActions.classList.toggle("hidden", ride.status !== "WAITING");
    if (ride.status === "WAITING" && ride.early_dispatch_fare) {
      dispatchEarlyBtn.textContent = `Dispatch Early (₹${ride.early_dispatch_fare}/seat split)`;
      dispatchEarlyBtn.classList.remove("hidden");
    } else {
      dispatchEarlyBtn.classList.add("hidden");
    }

    expiredBanner.classList.toggle("hidden", ride.status !== "EXPIRED");
    dispatchBanner.classList.toggle("hidden", ride.status !== "DISPATCHED");
    chatPanel.classList.toggle(
      "hidden",
      ride.status === "EXPIRED" || ride.status === "COMPLETED"
    );

    if ((ride.status === "ASSIGNED" || ride.status === "STARTED" || ride.status === "COMPLETED") && ride.driver) {
      assignedPanel.classList.remove("hidden");
      assignedBanner.textContent =
        ride.status === "COMPLETED"
          ? "Trip Completed — Have a safe ride!"
          : ride.status === "STARTED"
          ? "Trip Started — Enjoy your ride!"
          : "Auto Assigned! Head to the stand pickup point.";
      assignedPodId.textContent = `Pod #${ride.ride_id}`;
      assignedAutoNumber.textContent = ride.driver.auto_number;
      assignedDriverName.textContent = ride.driver.name;
      assignedDriverPhone.innerHTML = `<a href="tel:${escapeHtml(ride.driver.phone)}" style="color: var(--info); text-decoration: none;">${escapeHtml(ride.driver.phone)}</a>`;
      assignedFare.textContent = `₹${ride.confirmed_fare_per_seat} / seat`;
      assignedPin.textContent = ride.boarding_pin || "----";

      const isHigherCustomFare =
        ride.status === "ASSIGNED" &&
        ride.driver_quoted_fare_per_seat !== null &&
        ride.driver_quoted_fare_per_seat > ride.standard_fare_per_seat;

      if (isHigherCustomFare && !fareApprovedLocally) {
        customFareText.textContent = `Driver quoted ₹${ride.driver_quoted_fare_per_seat}/seat (Standard: ₹${ride.standard_fare_per_seat}/seat). Approve or decline?`;
        customFarePrompt.classList.remove("hidden");
      } else {
        customFarePrompt.classList.add("hidden");
      }
    } else {
      assignedPanel.classList.add("hidden");
      customFarePrompt.classList.add("hidden");
      fareApprovedLocally = false;
    }
  }

  function connectRideSocket(rideId) {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (socket) {
      socket.close();
    }
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(`${proto}//${location.host}/ws/ride/${rideId}`);

    socket.onopen = () => setWsBadge("online", "Live");
    socket.onclose = () => {
      if (currentRideId) {
        setWsBadge("offline", "Reconnecting...");
        reconnectTimer = setTimeout(() => {
          if (currentRideId) connectRideSocket(currentRideId);
        }, 2000);
      }
    };
    socket.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      if (msg.event === "RIDE_UPDATE") {
        renderRideState(msg.data);
      } else if (msg.event === "DRIVER_ASSIGNED") {
        playChime();
        renderRideState(msg.data);
      } else if (msg.event === "RIDE_STARTED") {
        renderRideState(msg.data);
        showToast("Trip started! Enjoy your ride.", "success");
      } else if (msg.event === "RIDE_COMPLETED") {
        renderRideState(msg.data);
        showToast("Trip marked completed by driver!", "success");
      } else if (msg.event === "CHAT_MESSAGE") {
        chatMessages.push(msg.data);
        renderChat();
      } else if (msg.event === "POD_EXPIRED") {
        renderRideState(msg.data);
        showToast("Pod expired after 5 minutes without filling", "error");
      } else if (msg.event === "FARE_APPROVED") {
        fareApprovedLocally = true;
        renderRideState(msg.data);
        showToast("Custom fare approved!", "success");
      } else if (msg.event === "ERROR") {
        showToast(msg.data?.detail || "Connection error", "error");
      }
    };
  }

  joinForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const passengerName = nameInput.value.trim();
    const passengerPhone = phoneInput.value.trim() || null;
    if (!passengerName || !selectedRouteId) return;

    joinBtn.disabled = true;
    try {
      const res = await fetch("/api/passenger/join", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          route_id: selectedRouteId,
          passenger_name: passengerName,
          passenger_phone: passengerPhone,
          session_token: sessionToken,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Could not join pod", "error");
        return;
      }
      myPassengerName = passengerName;
      sessionStorage.setItem("metropod_passenger_name", passengerName);
      fareApprovedLocally = false;
      renderRideState(data);
      connectRideSocket(data.ride_id);
    } catch {
      showToast("Network error while joining pod", "error");
    } finally {
      joinBtn.disabled = false;
    }
  });

  copyInviteBtn.addEventListener("click", async () => {
    const url = `${location.origin}/passenger?route_id=${currentRouteId || selectedRouteId}`;
    try {
      await navigator.clipboard.writeText(url);
      showToast("Invite link copied! Share with fellow commuters.", "success");
    } catch {
      showToast(`Share URL: ${url}`, "info");
    }
  });

  leaveSeatBtn.addEventListener("click", async () => {
    if (!currentRideId || !myPassengerName) {
      leavePodBtn.click();
      return;
    }
    if (currentRideCount >= 2) {
      const ok = confirm(
        "Co-passengers are already waiting in this pod. Leaving now adds a ₹10 cancellation fee to your next ride. Leave anyway?"
      );
      if (!ok) return;
    }
    try {
      const res = await fetch("/api/passenger/leave", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ride_id: currentRideId,
          passenger_name: myPassengerName,
          session_token: sessionToken,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Could not leave seat", "error");
        return;
      }
      if (data.penalty_applied > 0) {
        showToast(`Left pod. ₹${data.penalty_applied} cancellation fee added.`, "error");
      } else {
        showToast("You left the pod", "info");
      }
      leavePodBtn.click();
    } catch {
      showToast("Network error", "error");
    }
  });

  async function sendChatMessage(text) {
    if (!currentRideId || !text.trim()) return;
    try {
      const res = await fetch(`/api/rides/${currentRideId}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sender_role: "passenger",
          sender_name: myPassengerName || "Passenger",
          message: text.trim(),
        }),
      });
      if (!res.ok) {
        const data = await res.json();
        showToast(data.detail || "Could not send message", "error");
      }
    } catch {
      showToast("Network error sending message", "error");
    }
  }

  chatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = chatInput.value.trim();
    if (!text) return;
    chatInput.value = "";
    await sendChatMessage(text);
  });

  document.querySelectorAll(".p-quick").forEach((btn) => {
    btn.addEventListener("click", () => sendChatMessage(btn.dataset.msg));
  });

  dispatchEarlyBtn.addEventListener("click", async () => {
    if (!currentRideId) return;
    dispatchEarlyBtn.disabled = true;
    try {
      const res = await fetch("/api/passenger/dispatch-early", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ride_id: currentRideId }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Could not dispatch early", "error");
        return;
      }
      renderRideState(data);
      showToast("Dispatched early! Alerting nearby auto drivers.", "success");
    } catch {
      showToast("Network error", "error");
    } finally {
      dispatchEarlyBtn.disabled = false;
    }
  });

  async function sendFareResponse(approve) {
    if (!currentRideId) return;
    try {
      const res = await fetch("/api/passenger/fare-response", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ride_id: currentRideId, approve }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Action failed", "error");
        return;
      }
      if (approve) {
        fareApprovedLocally = true;
      } else {
        showToast("Fare declined — alerting other drivers", "info");
      }
      renderRideState(data);
    } catch {
      showToast("Network error", "error");
    }
  }

  approveFareBtn.addEventListener("click", () => sendFareResponse(true));
  declineFareBtn.addEventListener("click", () => sendFareResponse(false));

  leavePodBtn.addEventListener("click", () => {
    sessionStorage.removeItem("metropod_ride_id");
    currentRideId = null;
    if (reconnectTimer) clearTimeout(reconnectTimer);
    if (socket) {
      socket.close();
      socket = null;
    }
    setWsBadge("waiting", "Idle");
    podSection.classList.add("hidden");
    joinSection.classList.remove("hidden");
    loadRoutes();
  });

  refreshRoutesBtn.addEventListener("click", loadRoutes);

  async function init() {
    await loadRoutes();
    if (myPassengerName) {
      nameInput.value = myPassengerName;
    }
    const savedRideId = sessionStorage.getItem("metropod_ride_id");
    if (savedRideId) {
      try {
        const res = await fetch(`/api/rides/${savedRideId}`);
        if (res.ok) {
          const ride = await res.json();
          renderRideState(ride);
          connectRideSocket(ride.ride_id);
        } else {
          sessionStorage.removeItem("metropod_ride_id");
        }
      } catch {
        sessionStorage.removeItem("metropod_ride_id");
      }
    }
  }

  init();
})();
