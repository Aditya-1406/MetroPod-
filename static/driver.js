(() => {
  const profileSection = document.getElementById("profile-section");
  const profileForm = document.getElementById("profile-form");
  const nameInput = document.getElementById("driver-name");
  const phoneInput = document.getElementById("driver-phone");
  const autoInput = document.getElementById("driver-auto");
  const zoneInput = document.getElementById("driver-zone");

  const driverBar = document.getElementById("driver-bar");
  const barName = document.getElementById("bar-name");
  const barMeta = document.getElementById("bar-meta");
  const toggleOnlineBtn = document.getElementById("toggle-online-btn");
  const editProfileBtn = document.getElementById("edit-profile-btn");
  const statTrips = document.getElementById("stat-trips");
  const statEarnings = document.getElementById("stat-earnings");

  const feedSection = document.getElementById("feed-section");
  const filterAllBtn = document.getElementById("filter-all");
  const filterZoneBtn = document.getElementById("filter-zone");
  const podsList = document.getElementById("pods-list");
  const podCounter = document.getElementById("pod-counter");

  const assignedSection = document.getElementById("assigned-section");
  const assignedTitle = document.getElementById("assigned-title");
  const assignedStatusBadge = document.getElementById("assigned-status-badge");
  const assignedRoute = document.getElementById("assigned-route");
  const assignedCount = document.getElementById("assigned-count");
  const assignedFare = document.getElementById("assigned-fare");
  const assignedPin = document.getElementById("assigned-pin");
  const assignedPassengers = document.getElementById("assigned-passengers");
  const driverChatBox = document.getElementById("driver-chat-box");
  const driverChatForm = document.getElementById("driver-chat-form");
  const driverChatInput = document.getElementById("driver-chat-input");
  const startRideBtn = document.getElementById("start-ride-btn");
  const completeRideBtn = document.getElementById("complete-ride-btn");

  const wsBadge = document.getElementById("ws-badge");
  const soundBtn = document.getElementById("sound-btn");
  const toastEl = document.getElementById("toast");

  let driverProfile = null;
  let activeAssignedRide = null;
  let driverChatMessages = [];
  let rideChatSocket = null;
  let dispatchedPods = new Map();
  let zoneFilterOnly = false;
  let socket = null;
  let reconnectTimer = null;
  let soundEnabled = localStorage.getItem("metropod_sound") !== "off";

  function escapeHtml(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function updateSoundBtn() {
    soundBtn.textContent = soundEnabled ? "Sound: ON" : "Sound: OFF";
  }
  updateSoundBtn();

  soundBtn.addEventListener("click", () => {
    soundEnabled = !soundEnabled;
    localStorage.setItem("metropod_sound", soundEnabled ? "on" : "off");
    updateSoundBtn();
  });

  function playAlertChime() {
    if (!soundEnabled) return;
    try {
      const ctx = new (window.AudioContext || window.webkitAudioContext)();
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "triangle";
      osc.frequency.setValueAtTime(523.25, ctx.currentTime);
      osc.frequency.setValueAtTime(783.99, ctx.currentTime + 0.1);
      gain.gain.setValueAtTime(0.14, ctx.currentTime);
      gain.gain.exponentialRampToValueAtTime(0.001, ctx.currentTime + 0.32);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start();
      osc.stop(ctx.currentTime + 0.33);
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

  function renderPods() {
    let pods = Array.from(dispatchedPods.values());
    if (zoneFilterOnly && driverProfile?.zone) {
      const z = driverProfile.zone.trim().toLowerCase();
      pods = pods.filter((p) => p.from_location.toLowerCase() === z);
    }

    podCounter.textContent = `${pods.length} waiting`;

    if (!driverProfile?.is_online) {
      podsList.innerHTML = '<p class="muted">You are currently Offline. Tap "Go Online" to receive 5/5 pod alerts.</p>';
      return;
    }

    if (!pods.length) {
      podsList.innerHTML =
        '<p class="muted">No 5/5 pods waiting right now. New pods appear here instantly.</p>';
      return;
    }

    podsList.innerHTML = "";
    pods.forEach((pod) => {
      const card = document.createElement("div");
      card.className = "card";
      card.style.background = "var(--surface-elevated)";
      card.style.padding = "14px";
      card.dataset.rideId = pod.ride_id;

      const totalFare = pod.total_standard_fare ?? pod.standard_fare_per_seat * pod.capacity;

      const seatLabel = pod.is_early_dispatch || pod.capacity < 5
        ? `${pod.current_count} / ${pod.capacity} (Early Split)`
        : `${pod.current_count} / ${pod.capacity} Seats`;

      card.innerHTML = `
        <div style="display: flex; justify-content: space-between; align-items: center;">
          <strong>Pod #${pod.ride_id}</strong>
          <span class="badge waiting">${escapeHtml(seatLabel)}</span>
        </div>
        <div class="route-title">${escapeHtml(pod.from_location)} → ${escapeHtml(pod.to_location)}</div>
        <div class="detail-grid">
          <div class="detail-item">
            <div class="detail-label">Standard / Seat</div>
            <div class="detail-value">₹${pod.standard_fare_per_seat}</div>
          </div>
          <div class="detail-item">
            <div class="detail-label">Total Auto Fare</div>
            <div class="detail-value total-fare-preview" style="color: var(--primary);">₹${totalFare}</div>
          </div>
        </div>
        <div class="field">
          <label for="custom-fare-${pod.ride_id}">Custom Fare / Seat (Optional ₹)</label>
          <input
            id="custom-fare-${pod.ride_id}"
            type="number"
            min="1"
            step="1"
            placeholder="Leave blank for ₹${pod.standard_fare_per_seat}/seat"
          />
        </div>
        <button type="button" class="btn btn-primary accept-btn">Accept Ride</button>
      `;

      const acceptBtn = card.querySelector(".accept-btn");
      const customInput = card.querySelector(`#custom-fare-${pod.ride_id}`);
      const totalPreview = card.querySelector(".total-fare-preview");

      customInput.addEventListener("input", () => {
        const val = parseInt(customInput.value.trim(), 10);
        if (Number.isFinite(val) && val > 0) {
          totalPreview.textContent = `₹${val * pod.capacity} (custom)`;
        } else {
          totalPreview.textContent = `₹${totalFare}`;
        }
      });

      acceptBtn.addEventListener("click", async () => {
        if (!driverProfile || !driverProfile.is_online) {
          showToast("Go online before accepting rides", "error");
          return;
        }
        const rawCustom = customInput.value.trim();
        const customFare = rawCustom ? parseInt(rawCustom, 10) : null;
        if (rawCustom && (!Number.isFinite(customFare) || customFare <= 0)) {
          showToast("Enter a valid positive fare", "error");
          return;
        }

        acceptBtn.disabled = true;
        try {
          const res = await fetch("/api/driver/accept", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              ride_id: pod.ride_id,
              driver_id: driverProfile.id,
              driver_name: driverProfile.name,
              driver_phone: driverProfile.phone,
              auto_number: driverProfile.auto_number,
              zone: driverProfile.zone,
              custom_fare_per_seat: customFare,
            }),
          });
          const data = await res.json();
          if (!res.ok) {
            showToast(data.detail || "Ride already accepted by another driver", "error");
            dispatchedPods.delete(pod.ride_id);
            renderPods();
            return;
          }
          dispatchedPods.delete(pod.ride_id);
          renderPods();
          showAssignedRide(data);
          showToast(`Pod #${pod.ride_id} assigned to you!`, "success");
        } catch {
          showToast("Network error while accepting ride", "error");
          acceptBtn.disabled = false;
        }
      });

      podsList.appendChild(card);
    });
  }

  function renderDriverChat() {
    if (!driverChatMessages.length) {
      driverChatBox.innerHTML =
        '<p class="muted" style="font-size: 0.82rem;">No messages yet. Message passengers if someone isn\'t at the gate.</p>';
      return;
    }
    driverChatBox.innerHTML = "";
    driverChatMessages.forEach((m) => {
      const div = document.createElement("div");
      div.className = `chat-msg ${m.sender_role === "driver" ? "driver" : "passenger"}`;
      const roleTag = m.sender_role === "driver" ? "You" : "Passenger";
      div.innerHTML = `
        <div class="chat-meta">
          <strong>${escapeHtml(m.sender_name)} (${roleTag})</strong>
        </div>
        <div>${escapeHtml(m.message)}</div>
      `;
      driverChatBox.appendChild(div);
    });
    driverChatBox.scrollTop = driverChatBox.scrollHeight;
  }

  function connectRideChatSocket(rideId) {
    if (rideChatSocket) {
      rideChatSocket.close();
      rideChatSocket = null;
    }
    if (!rideId) return;
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    rideChatSocket = new WebSocket(`${proto}//${location.host}/ws/ride/${rideId}`);
    rideChatSocket.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      if (msg.event === "CHAT_MESSAGE") {
        driverChatMessages.push(msg.data);
        renderDriverChat();
      } else if (
        (msg.event === "DRIVER_ASSIGNED" || msg.event === "RIDE_STARTED") &&
        Array.isArray(msg.data?.messages)
      ) {
        driverChatMessages = msg.data.messages;
        renderDriverChat();
      }
    };
  }

  function showAssignedRide(ride) {
    activeAssignedRide = ride;
    if (!ride) {
      assignedSection.classList.add("hidden");
      if (rideChatSocket) {
        rideChatSocket.close();
        rideChatSocket = null;
      }
      driverChatMessages = [];
      return;
    }
    assignedSection.classList.remove("hidden");
    assignedTitle.textContent = `Assigned Pod #${ride.ride_id}`;
    assignedStatusBadge.textContent = ride.status;
    assignedRoute.textContent = `${ride.from_location} → ${ride.to_location}`;
    assignedCount.textContent = `${ride.current_count} / ${ride.capacity}`;
    const total = ride.confirmed_fare_per_seat * ride.capacity;
    assignedFare.textContent = `₹${ride.confirmed_fare_per_seat}/seat (₹${total} total)`;
    assignedPin.textContent = ride.boarding_pin || "----";
    assignedPassengers.innerHTML = "";
    (ride.passengers || []).forEach((name, idx) => {
      const chip = document.createElement("span");
      chip.className = "chip";
      chip.textContent = `${idx + 1}. ${name}`;
      assignedPassengers.appendChild(chip);
    });

    startRideBtn.classList.toggle("hidden", ride.status !== "ASSIGNED");
    completeRideBtn.classList.toggle("hidden", ride.status !== "STARTED");

    driverChatMessages = ride.messages || [];
    renderDriverChat();
    if (!rideChatSocket || rideChatSocket.readyState > 1) {
      connectRideChatSocket(ride.ride_id);
    }
  }

  async function loadDashboard() {
    if (!driverProfile?.id) return;
    try {
      const res = await fetch(`/api/driver/${driverProfile.id}/dashboard`);
      if (!res.ok) return;
      const dash = await res.json();
      driverProfile = dash.driver;
      localStorage.setItem("metropod_driver", JSON.stringify(driverProfile));
      statTrips.textContent = dash.completed_trips;
      statEarnings.textContent = `₹${dash.total_earnings}`;
      toggleOnlineBtn.textContent = driverProfile.is_online ? "Go Offline" : "Go Online";
      showAssignedRide(dash.active_ride);
      renderPods();
    } catch {}
  }

  async function loadDispatchedPods() {
    try {
      const res = await fetch("/api/rides/dispatched");
      const pods = await res.json();
      dispatchedPods.clear();
      pods.forEach((pod) => dispatchedPods.set(pod.ride_id, pod));
      renderPods();
    } catch {
      showToast("Failed to load dispatched pods", "error");
    }
  }

  function connectDriverSocket() {
    if (reconnectTimer) {
      clearTimeout(reconnectTimer);
      reconnectTimer = null;
    }
    if (socket) {
      socket.close();
      socket = null;
    }
    if (!driverProfile?.is_online) {
      setWsBadge("offline", "Offline");
      return;
    }

    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    socket = new WebSocket(`${proto}//${location.host}/ws/driver`);

    socket.onopen = () => setWsBadge("online", "Online");
    socket.onclose = () => {
      if (driverProfile?.is_online) {
        setWsBadge("offline", "Reconnecting...");
        reconnectTimer = setTimeout(connectDriverSocket, 2000);
      } else {
        setWsBadge("offline", "Offline");
      }
    };
    socket.onmessage = (event) => {
      const msg = JSON.parse(event.data);
      if (msg.event === "NEW_POD_READY") {
        const pod = msg.data;
        dispatchedPods.set(pod.ride_id, pod);
        renderPods();
        playAlertChime();
        showToast(`New 5/5 Pod #${pod.ride_id}: ${pod.from_location} → ${pod.to_location}`, "info");
      } else if (msg.event === "POD_CLAIMED") {
        const rideId = msg.data?.ride_id;
        if (dispatchedPods.has(rideId)) {
          dispatchedPods.delete(rideId);
          renderPods();
        }
      }
    };
  }

  function enterOnlineMode(profile) {
    driverProfile = profile;
    localStorage.setItem("metropod_driver", JSON.stringify(profile));
    profileSection.classList.add("hidden");
    driverBar.classList.remove("hidden");
    feedSection.classList.remove("hidden");
    barName.textContent = `${profile.name} (${profile.auto_number})`;
    barMeta.textContent = `${profile.zone} · ${profile.phone}`;
    toggleOnlineBtn.textContent = profile.is_online ? "Go Offline" : "Go Online";

    loadDashboard();
    loadDispatchedPods();
    connectDriverSocket();
  }

  profileForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const res = await fetch("/api/driver/register", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          name: nameInput.value.trim(),
          phone: phoneInput.value.trim(),
          auto_number: autoInput.value.trim(),
          zone: zoneInput.value.trim() || "Sector 52 Metro",
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Could not save driver profile", "error");
        return;
      }
      enterOnlineMode(data);
    } catch {
      showToast("Network error saving driver profile", "error");
    }
  });

  toggleOnlineBtn.addEventListener("click", async () => {
    if (!driverProfile?.id) return;
    const nextOnline = !driverProfile.is_online;
    try {
      const res = await fetch("/api/driver/status", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ driver_id: driverProfile.id, is_online: nextOnline }),
      });
      if (!res.ok) return;
      driverProfile = await res.json();
      localStorage.setItem("metropod_driver", JSON.stringify(driverProfile));
      toggleOnlineBtn.textContent = driverProfile.is_online ? "Go Offline" : "Go Online";
      connectDriverSocket();
      if (driverProfile.is_online) {
        loadDispatchedPods();
      } else {
        renderPods();
      }
    } catch {
      showToast("Could not update status", "error");
    }
  });

  startRideBtn.addEventListener("click", async () => {
    if (!activeAssignedRide || !driverProfile?.id) return;
    startRideBtn.disabled = true;
    try {
      const res = await fetch("/api/driver/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ride_id: activeAssignedRide.ride_id,
          driver_id: driverProfile.id,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Could not start ride", "error");
        return;
      }
      showToast(`Pod #${data.ride_id} started!`, "success");
      showAssignedRide(data);
    } catch {
      showToast("Network error starting ride", "error");
    } finally {
      startRideBtn.disabled = false;
    }
  });

  async function sendDriverChat(text) {
    if (!activeAssignedRide || !driverProfile || !text.trim()) return;
    try {
      const res = await fetch(`/api/rides/${activeAssignedRide.ride_id}/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sender_role: "driver",
          sender_name: driverProfile.name,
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

  driverChatForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const text = driverChatInput.value.trim();
    if (!text) return;
    driverChatInput.value = "";
    await sendDriverChat(text);
  });

  document.querySelectorAll(".d-quick").forEach((btn) => {
    btn.addEventListener("click", () => sendDriverChat(btn.dataset.msg));
  });

  completeRideBtn.addEventListener("click", async () => {
    if (!activeAssignedRide || !driverProfile?.id) return;
    completeRideBtn.disabled = true;
    try {
      const res = await fetch("/api/driver/complete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ride_id: activeAssignedRide.ride_id,
          driver_id: driverProfile.id,
        }),
      });
      const data = await res.json();
      if (!res.ok) {
        showToast(data.detail || "Could not complete ride", "error");
        return;
      }
      showToast(`Pod #${data.ride_id} completed!`, "success");
      showAssignedRide(null);
      loadDashboard();
    } catch {
      showToast("Network error completing ride", "error");
    } finally {
      completeRideBtn.disabled = false;
    }
  });

  filterAllBtn.addEventListener("click", () => {
    zoneFilterOnly = false;
    filterAllBtn.classList.add("active");
    filterZoneBtn.classList.remove("active");
    renderPods();
  });

  filterZoneBtn.addEventListener("click", () => {
    zoneFilterOnly = true;
    filterZoneBtn.classList.add("active");
    filterAllBtn.classList.remove("active");
    renderPods();
  });

  editProfileBtn.addEventListener("click", () => {
    profileSection.classList.remove("hidden");
  });

  const saved = localStorage.getItem("metropod_driver");
  if (saved) {
    try {
      const parsed = JSON.parse(saved);
      nameInput.value = parsed.name || "";
      phoneInput.value = parsed.phone || "";
      autoInput.value = parsed.auto_number || "";
      zoneInput.value = parsed.zone || "Sector 52 Metro";
      enterOnlineMode(parsed);
    } catch {
      localStorage.removeItem("metropod_driver");
    }
  }
})();
