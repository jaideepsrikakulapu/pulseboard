(() => {
  "use strict";

  const root = document.getElementById("live-meeting");
  if (!root) return;

  const socket = window.pulseboardSocket;
  const byId = id => document.getElementById(id);
  const controls = byId("meeting-controls");
  const remoteGrid = byId("meeting-remote-grid");
  const localVideo = byId("meeting-local-video");
  const localTile = byId("meeting-local-tile");
  const placeholder = byId("meeting-placeholder");
  const createButton = byId("meeting-create");
  const joinButton = byId("meeting-join");
  const codeInput = byId("meeting-code");
  const shareCode = byId("meeting-share-code");
  const copyButton = byId("meeting-copy");
  const participantCount = byId("meeting-participant-count");

  let workspaceReady = false;
  let meetingActive = false;
  let meetingId = null;
  let meetingTitle = "";
  let localStream = new MediaStream();
  let screenStream = null;
  const peerConnections = new Map();
  const peerInfo = new Map();
  const pendingCandidates = new Map();
  let iceServers = [];

  try {
    const parsed = JSON.parse(root.dataset.iceServers || "[]");
    if (Array.isArray(parsed)) iceServers = parsed;
  } catch {
    iceServers = [];
  }

  function setStatus(message, state = "info") {
    const status = byId("meeting-status");
    if (!status) return;
    status.dataset.state = state;
    const text = status.querySelector("span");
    if (text) text.textContent = message;
  }

  function setSetupEnabled(enabled) {
    createButton.disabled = !enabled;
    joinButton.disabled = !enabled;
  }

  function updateParticipantCount() {
    if (participantCount) {
      participantCount.textContent = String((meetingActive ? 1 : 0) + peerConnections.size);
    }
  }

  function updateMediaControls() {
    const audioTrack = localStream.getAudioTracks()[0];
    const videoTrack = localStream.getVideoTracks()[0];
    const micButton = byId("meeting-mic");
    const cameraButton = byId("meeting-camera");
    const screenButton = byId("meeting-screen");

    if (micButton) {
      micButton.disabled = !meetingActive || !audioTrack;
      micButton.querySelector("b").textContent = audioTrack?.enabled ? "Mute" : "Unmute";
      micButton.classList.toggle("is-off", !audioTrack?.enabled);
    }
    if (cameraButton) {
      cameraButton.disabled = !meetingActive || !videoTrack;
      cameraButton.querySelector("b").textContent = videoTrack?.enabled ? "Camera off" : "Camera on";
      cameraButton.classList.toggle("is-off", !videoTrack?.enabled);
    }
    if (screenButton) {
      screenButton.disabled = !meetingActive || !navigator.mediaDevices?.getDisplayMedia;
      screenButton.classList.toggle("is-active", Boolean(screenStream));
      screenButton.querySelector("b").textContent = screenStream ? "Stop sharing" : "Share screen";
    }
  }

  function showMeetingStage() {
    if (placeholder) placeholder.hidden = meetingActive;
    if (localTile) localTile.hidden = !meetingActive;
    if (controls) controls.hidden = !meetingActive;
    if (localVideo && localStream) localVideo.srcObject = screenStream || localStream;
    updateMediaControls();
    updateParticipantCount();
  }

  async function acquireLocalMedia() {
    if (!navigator.mediaDevices?.getUserMedia) {
      localStream = new MediaStream();
      setStatus("This browser does not support camera and microphone access. Joining in listen-only mode.", "warning");
      return;
    }

    const attempts = [
      { audio: true, video: true },
      { audio: true, video: false },
      { audio: false, video: true }
    ];
    for (const constraints of attempts) {
      try {
        localStream = await navigator.mediaDevices.getUserMedia(constraints);
        const audioReady = localStream.getAudioTracks().length > 0;
        const videoReady = localStream.getVideoTracks().length > 0;
        if (audioReady && videoReady) {
          setStatus("Camera and microphone are ready. Joining the room…", "success");
        } else {
          setStatus(`Joining with ${audioReady ? "microphone" : "camera"} only. Check browser permissions for the other device.`, "warning");
        }
        if (localVideo) localVideo.srcObject = localStream;
        updateMediaControls();
        return;
      } catch (error) {
        // Try the next supported media combination. A user can still join in receive-only mode.
        if (error?.name === "NotFoundError" || error?.name === "OverconstrainedError") continue;
      }
    }

    localStream = new MediaStream();
    setStatus("Camera/microphone permission was not granted. Joining in listen-only mode.", "warning");
    if (localVideo) localVideo.srcObject = localStream;
    updateMediaControls();
  }

  function sendSignal(targetSid, signal) {
    if (!socket?.connected || !targetSid || !signal) return;
    socket.emit("meeting_signal", { to: targetSid, signal }, result => {
      if (result && !result.ok) setStatus(result.error || "Could not send meeting signal.", "warning");
    });
  }

  function makeRemoteTile(peer) {
    const sid = peer.sid;
    let tile = document.querySelector(`[data-meeting-peer="${CSS.escape(sid)}"]`);
    if (tile) return tile;

    tile = document.createElement("article");
    tile.className = "meeting-video-tile meeting-remote-tile";
    tile.dataset.meetingPeer = sid;

    const video = document.createElement("video");
    video.autoplay = true;
    video.playsInline = true;
    video.dataset.peerVideo = "";

    const initials = document.createElement("span");
    initials.className = "meeting-peer-initials";
    initials.textContent = (peer.username || "?").slice(0, 1).toUpperCase();

    const name = document.createElement("span");
    name.className = "meeting-video-name";
    name.textContent = peer.username || "Teammate";

    const state = document.createElement("span");
    state.className = "meeting-video-state";
    state.dataset.peerState = "";
    state.textContent = "Connecting…";

    tile.append(video, initials, name, state);
    remoteGrid.append(tile);
    return tile;
  }

  function updatePeerState(sid, text, state = "info") {
    const tile = document.querySelector(`[data-meeting-peer="${CSS.escape(sid)}"]`);
    const stateNode = tile?.querySelector("[data-peer-state]");
    if (stateNode) stateNode.textContent = text;
    if (tile) tile.dataset.state = state;
  }

  function removePeer(sid) {
    const pc = peerConnections.get(sid);
    if (pc) {
      pc.onicecandidate = null;
      pc.ontrack = null;
      pc.close();
    }
    peerConnections.delete(sid);
    peerInfo.delete(sid);
    pendingCandidates.delete(sid);
    document.querySelector(`[data-meeting-peer="${CSS.escape(sid)}"]`)?.remove();
    updateParticipantCount();
  }

  async function flushPendingCandidates(sid, pc) {
    const queued = pendingCandidates.get(sid) || [];
    pendingCandidates.delete(sid);
    for (const candidate of queued) {
      try {
        await pc.addIceCandidate(candidate);
      } catch (error) {
        console.warn("Unable to apply queued ICE candidate", error);
      }
    }
  }

  async function createPeerConnection(peer, shouldOffer = false) {
    if (!peer?.sid) return null;
    if (peerConnections.has(peer.sid)) return peerConnections.get(peer.sid);

    const pc = new RTCPeerConnection({ iceServers });
    peerConnections.set(peer.sid, pc);
    peerInfo.set(peer.sid, { username: peer.username || "Teammate" });
    const tile = makeRemoteTile(peer);

    const tracks = localStream?.getTracks?.() || [];
    tracks.forEach(track => pc.addTrack(track, localStream));
    if (!localStream.getAudioTracks().length) pc.addTransceiver("audio", { direction: "recvonly" });
    // Keep a send-capable video transceiver so screen sharing still works when
    // the participant joins without granting camera access.
    if (!localStream.getVideoTracks().length) pc.addTransceiver("video", { direction: "sendrecv" });

    pc.onicecandidate = event => {
      if (event.candidate) sendSignal(peer.sid, { type: "candidate", candidate: event.candidate.toJSON() });
    };

    pc.ontrack = event => {
      const video = tile.querySelector("video");
      if (video) {
        if (event.streams && event.streams[0]) {
          video.srcObject = event.streams[0];
        } else {
          const stream = video.srcObject instanceof MediaStream ? video.srcObject : new MediaStream();
          stream.addTrack(event.track);
          video.srcObject = stream;
        }
        video.play().catch(() => {});
      }
      tile.classList.add("has-media");
      const initials = tile.querySelector(".meeting-peer-initials");
      if (initials) initials.hidden = true;
      updatePeerState(peer.sid, "Live", "success");
    };

    pc.onconnectionstatechange = () => {
      const state = pc.connectionState;
      if (state === "connected") updatePeerState(peer.sid, "Live", "success");
      else if (state === "connecting" || state === "new") updatePeerState(peer.sid, "Connecting…", "info");
      else if (state === "disconnected") updatePeerState(peer.sid, "Connection interrupted", "warning");
      else if (state === "failed") updatePeerState(peer.sid, "Connection failed · check network/TURN", "error");
      else if (state === "closed") removePeer(peer.sid);
    };

    updateParticipantCount();
    if (shouldOffer) {
      try {
        const offer = await pc.createOffer();
        await pc.setLocalDescription(offer);
        sendSignal(peer.sid, { type: "offer", sdp: pc.localDescription.toJSON() });
      } catch (error) {
        setStatus(`Could not connect to ${peer.username || "a teammate"}: ${error.message}`, "error");
      }
    }
    return pc;
  }

  async function handleSignal(message) {
    if (!meetingActive || !message?.from || !message.signal) return;
    const peer = { sid: message.from, username: message.username || "Teammate" };
    const pc = await createPeerConnection(peer, false);
    const signal = message.signal;

    try {
      if (signal.type === "offer" && signal.sdp) {
        await pc.setRemoteDescription(new RTCSessionDescription(signal.sdp));
        await flushPendingCandidates(peer.sid, pc);
        const answer = await pc.createAnswer();
        await pc.setLocalDescription(answer);
        sendSignal(peer.sid, { type: "answer", sdp: pc.localDescription.toJSON() });
      } else if (signal.type === "answer" && signal.sdp) {
        await pc.setRemoteDescription(new RTCSessionDescription(signal.sdp));
        await flushPendingCandidates(peer.sid, pc);
      } else if (signal.type === "candidate" && signal.candidate) {
        const candidate = new RTCIceCandidate(signal.candidate);
        if (pc.remoteDescription) {
          await pc.addIceCandidate(candidate);
        } else {
          const queue = pendingCandidates.get(peer.sid) || [];
          queue.push(candidate);
          pendingCandidates.set(peer.sid, queue);
        }
      }
    } catch (error) {
      console.warn("Meeting signaling error", error);
      updatePeerState(peer.sid, "Negotiation error", "error");
    }
  }

  function setRoomCode(code) {
    if (shareCode) shareCode.value = code || "";
    if (codeInput && code) codeInput.value = code;
    if (copyButton) copyButton.disabled = !code;
    if (byId("meeting-share-hint")) {
      byId("meeting-share-hint").textContent = code
        ? "Share this code only with people in this workspace. It expires after eight hours."
        : "Create a room to generate a secure, time-limited invite code.";
    }
  }

  async function joinRoom(code) {
    if (!workspaceReady || !socket?.connected) {
      setStatus("The live workspace connection is not ready yet. Wait for it to reconnect.", "warning");
      return;
    }
    if (!code || code.length > 512) {
      setStatus("Paste a valid meeting invite code.", "error");
      return;
    }
    if (meetingActive) await leaveMeeting(false);

    setSetupEnabled(false);
    setStatus("Preparing your camera and microphone…", "info");
    await acquireLocalMedia();
    if (!workspaceReady || !socket?.connected) {
      localStream.getTracks().forEach(track => track.stop());
      localStream = new MediaStream();
      setSetupEnabled(false);
      setStatus("The workspace disconnected while preparing your devices. Reconnect before joining.", "warning");
      showMeetingStage();
      return;
    }

    socket.emit("meeting_join", { code }, async result => {
      if (!result || !result.ok) {
        localStream.getTracks().forEach(track => track.stop());
        localStream = new MediaStream();
        setSetupEnabled(workspaceReady);
        setStatus(result?.error || "Could not join this meeting.", "error");
        showMeetingStage();
        return;
      }

      meetingActive = true;
      meetingId = result.meeting_id;
      meetingTitle = result.title || "Team meeting";
      setRoomCode(result.code || code);
      setStatus(`You joined “${meetingTitle}”. Waiting for teammates…`, "success");
      showMeetingStage();
      setSetupEnabled(false);

      for (const peer of result.peers || []) {
        await createPeerConnection(peer, true);
      }
      updateParticipantCount();
    });
  }

  async function createMeeting() {
    if (!workspaceReady || !socket?.connected) {
      setStatus("The live workspace connection is not ready yet.", "warning");
      return;
    }
    setSetupEnabled(false);
    setStatus("Creating a secure meeting room…", "info");
    socket.emit("meeting_create", { title: byId("meeting-title")?.value || "" }, async result => {
      if (!result || !result.ok) {
        setSetupEnabled(workspaceReady);
        setStatus(result?.error || "Could not create a meeting room.", "error");
        return;
      }
      setRoomCode(result.code);
      await joinRoom(result.code);
    });
  }

  async function leaveMeeting(notifyServer = true) {
    if (notifyServer && socket?.connected && meetingActive) {
      socket.emit("meeting_leave", {}, () => {});
    }
    meetingActive = false;
    meetingId = null;
    meetingTitle = "";
    peerConnections.forEach(pc => pc.close());
    peerConnections.clear();
    peerInfo.clear();
    pendingCandidates.clear();
    remoteGrid?.replaceChildren();

    if (screenStream) {
      const activeShare = screenStream;
      screenStream = null;
      activeShare.getTracks().forEach(track => {
        track.onended = null;
        track.stop();
      });
    }
    if (localStream) localStream.getTracks().forEach(track => track.stop());
    localStream = new MediaStream();
    if (localVideo) localVideo.srcObject = null;

    setSetupEnabled(workspaceReady && Boolean(socket?.connected));
    showMeetingStage();
    setStatus("You left the meeting. Create a room or join with another code.", "info");
  }

  function toggleTrack(kind) {
    const tracks = kind === "audio" ? localStream.getAudioTracks() : localStream.getVideoTracks();
    if (!tracks.length) {
      setStatus(`No ${kind === "audio" ? "microphone" : "camera"} track was granted. Leave and rejoin after allowing access in your browser.`, "warning");
      return;
    }
    tracks[0].enabled = !tracks[0].enabled;
    updateMediaControls();
    setStatus(`${kind === "audio" ? "Microphone" : "Camera"} ${tracks[0].enabled ? "on" : "off"}.`, "success");
  }

  function getVideoSender(pc) {
    return pc.getSenders().find(sender => sender.track?.kind === "video")
      || pc.getTransceivers().find(transceiver => transceiver.receiver?.track?.kind === "video")?.sender
      || null;
  }

  async function stopScreenShare(showMessage = true) {
    const activeShare = screenStream;
    // Clear the reference and detach onended before stopping tracks. Otherwise
    // a user clicking Stop can accidentally trigger a second screen-share prompt.
    screenStream = null;
    activeShare?.getTracks().forEach(track => {
      track.onended = null;
      track.stop();
    });

    const cameraTrack = localStream.getVideoTracks()[0] || null;
    for (const pc of peerConnections.values()) {
      const sender = getVideoSender(pc);
      if (sender) {
        try {
          await sender.replaceTrack(cameraTrack);
        } catch (error) {
          console.warn("Could not restore the camera track", error);
        }
      }
    }
    if (localVideo) localVideo.srcObject = localStream;
    localTile?.classList.remove("is-sharing");
    updateMediaControls();
    if (showMessage) setStatus("Screen sharing stopped.", "info");
  }

  async function toggleScreenShare() {
    if (screenStream) {
      await stopScreenShare(true);
      return;
    }
    if (!navigator.mediaDevices?.getDisplayMedia) {
      setStatus("Screen sharing is not supported by this browser.", "warning");
      return;
    }

    try {
      const nextShare = await navigator.mediaDevices.getDisplayMedia({ video: true });
      const screenTrack = nextShare.getVideoTracks()[0];
      if (!screenTrack) {
        nextShare.getTracks().forEach(track => track.stop());
        throw new Error("No screen track was returned.");
      }
      screenStream = nextShare;
      for (const pc of peerConnections.values()) {
        const sender = getVideoSender(pc);
        if (sender) await sender.replaceTrack(screenTrack);
      }
      if (localVideo) localVideo.srcObject = screenStream;
      localTile?.classList.add("is-sharing");
      screenTrack.onended = () => {
        if (screenStream === nextShare) stopScreenShare(true);
      };
      updateMediaControls();
      setStatus("You are sharing your screen.", "success");
    } catch (error) {
      if (screenStream) await stopScreenShare(false);
      updateMediaControls();
      setStatus(error.message || "Screen sharing was cancelled or unavailable.", "warning");
    }
  }

  createButton?.addEventListener("click", createMeeting);
  joinButton?.addEventListener("click", () => joinRoom(codeInput?.value.trim() || ""));
  codeInput?.addEventListener("keydown", event => {
    if (event.key === "Enter") {
      event.preventDefault();
      joinRoom(codeInput.value.trim());
    }
  });
  copyButton?.addEventListener("click", async () => {
    const code = shareCode?.value || "";
    if (!code) return;
    try {
      await navigator.clipboard.writeText(code);
      setStatus("Meeting invite code copied. Share it with workspace members.", "success");
    } catch {
      shareCode?.select();
      setStatus("Select and copy the invite code manually.", "warning");
    }
  });
  byId("meeting-mic")?.addEventListener("click", () => toggleTrack("audio"));
  byId("meeting-camera")?.addEventListener("click", () => toggleTrack("video"));
  byId("meeting-screen")?.addEventListener("click", toggleScreenShare);
  byId("meeting-leave")?.addEventListener("click", () => leaveMeeting(true));

  window.addEventListener("pulseboard:workspace-ready", () => {
    workspaceReady = true;
    setSetupEnabled(true);
    setStatus("Connected to this workspace. Create a room or join with an invite code.", "success");
  });
  window.addEventListener("pulseboard:workspace-disconnected", () => {
    workspaceReady = false;
    setSetupEnabled(false);
    if (meetingActive) leaveMeeting(false);
    setStatus("Workspace connection lost. Reconnecting…", "warning");
  });

  socket?.on("meeting_peer_joined", member => {
    if (!meetingActive || !member?.sid) return;
    makeRemoteTile(member);
    updatePeerState(member.sid, "Joining…", "info");
    updateParticipantCount();
    setStatus(`${member.username || "A teammate"} joined the room.`, "success");
  });
  socket?.on("meeting_peer_left", data => {
    if (!data?.sid) return;
    const name = peerInfo.get(data.sid)?.username || "A teammate";
    removePeer(data.sid);
    if (meetingActive) setStatus(`${name} left the room.`, "info");
  });
  socket?.on("meeting_signal", handleSignal);

  // Socket.IO disconnect ends the server-side meeting membership; stop local devices as well.
  window.addEventListener("beforeunload", () => {
    if (localStream) localStream.getTracks().forEach(track => track.stop());
    if (screenStream) screenStream.getTracks().forEach(track => track.stop());
    peerConnections.forEach(pc => pc.close());
  });

  // The workspace connection may have completed before this script loaded.
  if (window.pulseboardWorkspaceReady && socket?.connected) {
    workspaceReady = true;
    setSetupEnabled(true);
    setStatus("Connected to this workspace. Create a room or join with an invite code.", "success");
  } else {
    setSetupEnabled(false);
    if (!navigator.mediaDevices?.getUserMedia) {
      setStatus("Use a modern browser on HTTPS or localhost for live camera and microphone calls.", "warning");
    } else {
      setStatus("Connecting to your workspace…", "info");
    }
  }
  updateParticipantCount();
})();
