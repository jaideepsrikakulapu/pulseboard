(() => {
  "use strict";

  const root = document.querySelector(".workspace-page");
  if (!root || typeof window.io !== "function") return;

  const projectId = Number(root.dataset.projectId);
  const currentUserId = Number(document.body.dataset.userId || 0);
  const isProjectOwner = Number(root.dataset.ownerId || 0) === currentUserId;
  const csrf = document.querySelector('meta[name="csrf-token"]')?.content || "";
  const socket = window.io({ transports: ["websocket", "polling"] });
  const byId = id => document.getElementById(id);

  // The meeting page reuses this authenticated connection instead of opening a second socket.
  window.pulseboardSocket = socket;
  window.pulseboardProjectId = projectId;

  const board = byId("kanban-board");
  const chatBox = byId("chat-messages");
  const chatForm = byId("chat-form");
  const chatInput = byId("chat-input");
  const taskDialog = byId("task-dialog");
  const taskForm = byId("task-form");
  const workspaceSection = root.dataset.section || "";
  const chatUrl = `/workspace/${projectId}/chat`;
  const unreadStorageKey = `pulseboard:unread:${projectId}:${currentUserId}`;
  const seenStorageKey = `pulseboard:seen:${projectId}:${currentUserId}`;

  let unreadMessageCount = 0;
  try {
    unreadMessageCount = Math.max(0, Number(localStorage.getItem(unreadStorageKey)) || 0);
  } catch {
    unreadMessageCount = 0;
  }
  let draggedTaskId = null;
  let typingTimer = null;
  let unreadChatMessages = 0;
  let pendingSimulation = null;

  function toast(message, type = "success") {
    if (typeof window.showToast === "function") window.showToast(message, type);
  }

  async function api(url, options = {}) {
    const response = await fetch(url, {
      ...options,
      headers: {
        ...(options.body ? { "Content-Type": "application/json" } : {}),
        ...(csrf ? { "X-CSRFToken": csrf } : {}),
        ...(options.headers || {})
      },
      cache: "no-store"
    });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
    return data;
  }

  function makeTaskCard(task) {
    const card = document.createElement("article");
    card.className = "task-card";
    card.draggable = true;
    card.dataset.taskId = String(task.id);
    card.dataset.status = task.status;

    const top = document.createElement("div");
    top.className = "task-card-top";
    const priority = document.createElement("span");
    priority.className = `priority-label priority-${task.priority}`;
    priority.textContent = task.priority;
    top.append(priority);

    if (isProjectOwner || Number(task.creator_id) === currentUserId || Number(task.assignee_id) === currentUserId) {
      const remove = document.createElement("button");
      remove.className = "task-menu delete-task";
      remove.type = "button";
      remove.title = "Delete task";
      remove.setAttribute("aria-label", "Delete task");
      remove.textContent = "×";
      top.append(remove);
    }

    const title = document.createElement("h3");
    title.textContent = String(task.title || "");
    card.append(top, title);

    if (task.description) {
      const description = document.createElement("p");
      description.textContent = String(task.description);
      card.append(description);
    }

    const foot = document.createElement("div");
    foot.className = "task-card-foot";
    const avatar = document.createElement("span");
    avatar.className = "assignee-avatar";
    avatar.textContent = (task.assignee || "?").slice(0, 1).toUpperCase();
    const assignee = document.createElement("small");
    assignee.textContent = task.assignee || "Unassigned";
    const id = document.createElement("span");
    id.className = "task-id";
    id.textContent = `#${task.id}`;
    foot.append(avatar, assignee, id);
    card.append(foot);
    return card;
  }

  function updateCounts() {
    document.querySelectorAll(".kanban-column").forEach(column => {
      const list = column.querySelector(".task-list");
      const count = column.querySelector(".column-count");
      if (list && count) count.textContent = String(list.children.length);
    });
  }

  function applyTaskSearch() {
    const search = byId("task-search");
    if (!search) return;
    const query = search.value.trim().toLowerCase();
    document.querySelectorAll(".task-card").forEach(card => {
      card.hidden = Boolean(query) && !card.textContent.toLowerCase().includes(query);
    });
  }

  function putTask(task) {
    if (!task || !task.id) return;
    const old = document.querySelector(`[data-task-id="${Number(task.id)}"]`);
    if (old) old.remove();
    const target = document.querySelector(`.task-list[data-drop-status="${CSS.escape(task.status)}"]`);
    if (target) target.prepend(makeTaskCard(task));
    updateCounts();
    applyTaskSearch();
  }
  function updateChatUnreadBadge() {
    const badge = document.getElementById("workspace-chat-unread");

    if (!badge) return;

    badge.hidden = unreadMessageCount <= 0;

    badge.textContent =
        unreadMessageCount > 99
            ? "99+"
            : String(unreadMessageCount);
}

function saveChatUnreadCount() {
    try {
        if (unreadMessageCount > 0) {
            localStorage.setItem(
                unreadStorageKey,
                String(unreadMessageCount)
            );
        } else {
            localStorage.removeItem(unreadStorageKey);
        }
    } catch (error) {
        console.warn("Could not save unread count.");
    }

    updateChatUnreadBadge();
}

function hasSeenChatMessage(messageId) {
    try {
        const ids = JSON.parse(
            localStorage.getItem(seenStorageKey) || "[]"
        );

        if (ids.includes(Number(messageId))) return true;

        ids.push(Number(messageId));

        localStorage.setItem(
            seenStorageKey,
            JSON.stringify(ids.slice(-100))
        );

        return false;
    } catch (error) {
        return false;
    }
}

function notifyIncomingChatMessage(message, chatAtBottom) {
    if (Number(message.user_id) === currentUserId) return;
    if (message.id && hasSeenChatMessage(message.id)) return;

    const chatIsActive = workspaceSection === "chat" && !document.hidden && chatAtBottom;
    if (chatIsActive) return;

    unreadMessageCount += 1;
    saveChatUnreadCount();

    const username = message.username || "A teammate";
    const body = String(message.body || "New message");

    if (!document.hidden && typeof window.showToast === "function") {
      window.showToast(`New message from ${username}: ${body.slice(0, 65)}`, "info");
    }

    if ("Notification" in window && Notification.permission === "granted") {
      try {
        const notification = new Notification(`New message from ${username}`, {
          body: body.slice(0, 150),
          tag: `pulseboard-${projectId}-${message.id}`
        });
        notification.onclick = () => {
          window.focus();
          window.location.href = chatUrl;
          notification.close();
        };
      } catch (error) {
        console.warn("Desktop notification failed.", error);
      }
    }
}

function updateNewMessagesButton() {
  const button = byId("chat-new-messages");
  if (!button) return;
  button.hidden = unreadChatMessages === 0;
  button.textContent = unreadChatMessages > 0
    ? `↓ ${unreadChatMessages} new message${unreadChatMessages === 1 ? "" : "s"}`
    : "↓ New messages";
}

function clearChatUnreadState() {
  unreadChatMessages = 0;
  updateNewMessagesButton();
  if (workspaceSection === "chat") {
    unreadMessageCount = 0;
    saveChatUnreadCount();
  }
}
const notificationButton =
    document.getElementById("chat-notification-toggle");

if (notificationButton) {
    notificationButton.addEventListener("click", async () => {

        if (!("Notification" in window)) {
            window.showToast(
                "Your browser does not support notifications.",
                "error"
            );
            return;
        }

        const permission = await Notification.requestPermission();

        if (permission === "granted") {
            notificationButton.textContent = "🔔";
            window.showToast("Desktop notifications enabled.");
        } else {
            window.showToast(
                "Please allow notifications in browser settings.",
                "error"
            );
        }
    });
}
function appendChat(message) {
  if (!message) return;

  const chatAtBottom = chatBox
    ? chatBox.scrollHeight - chatBox.scrollTop - chatBox.clientHeight < 90
    : false;
  const shouldStickToBottom = chatAtBottom && !document.hidden;
  const isOwnMessage = Number(message.user_id) === currentUserId;

  notifyIncomingChatMessage(message, shouldStickToBottom);

  // Other workspace pages receive notifications but do not render chat bubbles.
  if (!chatBox) return;

  const row = document.createElement("div");
  row.className = "chat-message" + (isOwnMessage ? " own-message" : "");
  row.dataset.chatMessage = "";

  const avatar = document.createElement("span");
  avatar.className = "chat-avatar";
  avatar.textContent = (message.username || "?").slice(0, 1).toUpperCase();

  // Keep live messages structurally identical to messages rendered by Jinja.
  const content = document.createElement("div");
  content.className = "chat-message-content";

  const author = document.createElement("div");
  author.className = "chat-message-author";
  const name = document.createElement("b");
  name.textContent = message.username || "Unknown";
  const time = document.createElement("small");
  const createdAt = message.created_at ? new Date(message.created_at) : new Date();
  time.textContent = Number.isNaN(createdAt.getTime()) ? "" : createdAt.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit"
  });
  author.append(name, time);

  const bubble = document.createElement("div");
  bubble.className = "chat-bubble";
  const body = document.createElement("p");
  body.textContent = String(message.body || "");
  bubble.append(body);
  content.append(author, bubble);
  row.append(avatar, content);
  chatBox.append(row);

  // Respect the reader's scroll position instead of forcing them to the bottom.
  if (shouldStickToBottom || isOwnMessage) {
    chatBox.scrollTop = chatBox.scrollHeight;
    clearChatUnreadState();
  } else {
    unreadChatMessages += 1;
    updateNewMessagesButton();
  }

  filterChatMessages();
}

  function appendActivity(item) {
    const list = byId("activity-list");
    if (!list || !item) return;
    byId("activity-empty")?.remove();

    const category = /task|priority|assignment|moved|renamed|deleted|created/i.test(item.message || "") ? "tasks" : "team";
    const row = document.createElement("article");
    row.className = "activity-item";
    row.dataset.activityEntry = "";
    row.dataset.category = category;

    const marker = document.createElement("span");
    marker.className = "activity-timeline-marker";
    const markerDot = document.createElement("i");
    marker.append(markerDot);

    const copy = document.createElement("div");
    copy.className = "activity-event-copy";
    const message = document.createElement("p");
    message.textContent = String(item.message || "");
    const meta = document.createElement("small");
    const created = item.created_at ? new Date(item.created_at) : new Date();
    meta.textContent = `${item.username || "Team"} · ${created.toLocaleString()}`;
    copy.append(message, meta);

    const tag = document.createElement("span");
    tag.className = "activity-event-tag";
    tag.textContent = category === "tasks" ? "TASK" : "TEAM";
    row.append(marker, copy, tag);
    list.prepend(row);
    while (list.querySelectorAll("[data-activity-entry]").length > 80) {
      list.querySelector("[data-activity-entry]:last-of-type")?.remove();
    }
    const total = byId("activity-total");
    if (total) total.textContent = String(list.querySelectorAll("[data-activity-entry]").length);
    filterActivity();
  }

  function renderPresence(users) {
    const list = byId("presence-list");
    if (list) {
      list.replaceChildren();
      if (!users.length) {
        const empty = document.createElement("span");
        empty.className = "muted-small";
        empty.textContent = "No teammates online";
        list.append(empty);
      }
      users.forEach(user => {
        const item = document.createElement("div");
        item.className = "presence-user";
        const avatar = document.createElement("span");
        avatar.className = "avatar avatar-presence";
        avatar.textContent = (user.username || "?").slice(0, 1).toUpperCase();
        const name = document.createElement("span");
        name.textContent = user.username || "Teammate";
        const dot = document.createElement("i");
        dot.className = "presence-online";
        item.append(avatar, name, dot);
        list.append(item);
      });
    }

    const count = Number(users.length || 0);
    if (byId("online-count")) byId("online-count").textContent = String(count);
    if (byId("chat-online-count")) byId("chat-online-count").textContent = String(count);
    const onlineNames = new Set(users.map(user => user.username));
    document.querySelectorAll(".chat-member-row[data-username]").forEach(row => {
      row.classList.toggle("is-online", onlineNames.has(row.dataset.username));
    });
  }

  socket.on("connect", () => {
    if (byId("connection-label")) byId("connection-label").textContent = "Live connection established";
    byId("connection-dot")?.classList.add("connected");
    if (byId("chat-connection-state")) byId("chat-connection-state").textContent = "connected";
    socket.emit("join_project", { project_id: projectId }, result => {
      if (!result || !result.ok) {
        toast(result?.error || "Could not join live workspace.", "error");
        return;
      }
      window.pulseboardWorkspaceReady = true;
      window.pulseboardWorkspaceSession = result;
      window.dispatchEvent(new CustomEvent("pulseboard:workspace-ready", { detail: result }));
    });
  });

  socket.on("disconnect", () => {
    if (byId("connection-label")) byId("connection-label").textContent = "Reconnecting…";
    byId("connection-dot")?.classList.remove("connected");
    if (byId("chat-connection-state")) byId("chat-connection-state").textContent = "reconnecting";
    window.pulseboardWorkspaceReady = false;
    window.pulseboardWorkspaceSession = null;
    window.dispatchEvent(new CustomEvent("pulseboard:workspace-disconnected"));
  });

  socket.on("connect_error", () => {
    if (byId("connection-label")) byId("connection-label").textContent = "Connection unavailable";
  });

  socket.on("force_logout", () => {
    socket.disconnect();
    window.location.assign("/login");
  });

  // Refresh shared presence before its server-side TTL expires.
  window.setInterval(() => {
    if (socket.connected) socket.emit("presence_heartbeat", {});
  }, 20000);

  socket.on("task_created", task => {
    putTask(task);
    if (board) toast("A teammate added a task.");
    if (byId("pulse-intelligence")) loadPulseInsights();
  });
  socket.on("task_updated", task => {
    putTask(task);
    if (byId("pulse-intelligence")) loadPulseInsights();
  });
  socket.on("task_deleted", data => {
    document.querySelector(`[data-task-id="${Number(data.id)}"]`)?.remove();
    updateCounts();
    if (byId("pulse-intelligence")) loadPulseInsights();
  });
  socket.on("chat_message", appendChat);
  socket.on("activity_new", appendActivity);
  socket.on("presence_updated", data => renderPresence(Array.isArray(data.users) ? data.users : []));
  socket.on("user_typing", data => {
    const typing = byId("typing-indicator");
    if (!typing) return;
    typing.textContent = `${data.username || "A teammate"} is typing…`;
    window.clearTimeout(typingTimer);
    typingTimer = window.setTimeout(() => { typing.textContent = ""; }, 1800);
  });

  // Board-only controls are attached only on the board page.
  if (board) {
    board.addEventListener("dragstart", event => {
      const card = event.target.closest(".task-card");
      if (!card) return;
      draggedTaskId = card.dataset.taskId;
      event.dataTransfer.effectAllowed = "move";
      event.dataTransfer.setData("text/plain", draggedTaskId);
      card.classList.add("dragging");
    });

    board.addEventListener("dragend", event => {
      event.target.closest(".task-card")?.classList.remove("dragging");
      document.querySelectorAll(".task-list").forEach(list => list.classList.remove("drag-target"));
    });

    board.querySelectorAll(".task-list").forEach(list => {
      list.addEventListener("dragover", event => {
        event.preventDefault();
        list.classList.add("drag-target");
      });
      list.addEventListener("dragleave", () => list.classList.remove("drag-target"));
      list.addEventListener("drop", async event => {
        event.preventDefault();
        list.classList.remove("drag-target");
        const taskId = event.dataTransfer.getData("text/plain") || draggedTaskId;
        const status = list.dataset.dropStatus;
        if (!taskId || !status) return;
        try {
          const result = await api(`/api/tasks/${taskId}`, {
            method: "PATCH",
            body: JSON.stringify({ status })
          });
          if (result.task) putTask(result.task);
        } catch (error) {
          toast(error.message, "error");
        }
      });
    });

    board.addEventListener("click", async event => {
      const button = event.target.closest(".delete-task");
      if (!button) return;
      const card = button.closest(".task-card");
      if (!card || !window.confirm("Delete this task permanently?")) return;
      try {
        await api(`/api/tasks/${card.dataset.taskId}`, { method: "DELETE" });
        toast("Task deleted.");
      } catch (error) {
        toast(error.message, "error");
      }
    });

    byId("new-task-button")?.addEventListener("click", () => {
      byId("task-status").value = "backlog";
      taskDialog?.showModal();
    });
    document.querySelectorAll("[data-add-status]").forEach(button => {
      button.addEventListener("click", () => {
        byId("task-status").value = button.dataset.addStatus;
        taskDialog?.showModal();
        byId("task-title")?.focus();
      });
    });
    byId("close-task-dialog")?.addEventListener("click", () => taskDialog?.close());
    byId("cancel-task")?.addEventListener("click", () => taskDialog?.close());

    taskForm?.addEventListener("submit", async event => {
      event.preventDefault();
      const data = {
        title: byId("task-title").value.trim(),
        description: byId("task-description").value.trim(),
        priority: byId("task-priority").value,
        assignee_id: byId("task-assignee").value || null,
        status: byId("task-status").value
      };
      try {
        const result = await api(`/api/workspaces/${projectId}/tasks`, {
          method: "POST",
          body: JSON.stringify(data)
        });
        if (result.task) putTask(result.task);
        taskForm.reset();
        taskDialog?.close();
        toast("Task created.");
      } catch (error) {
        toast(error.message, "error");
      }
    });

    byId("task-search")?.addEventListener("input", applyTaskSearch);
  }

  // Chat-only controls.
  function filterChatMessages() {
    if (!chatBox) return;
    const query = (byId("chat-search-input")?.value || "").trim().toLowerCase();
    let visible = 0;
    chatBox.querySelectorAll("[data-chat-message]").forEach(row => {
      const match = !query || row.textContent.toLowerCase().includes(query);
      row.hidden = !match;
      if (match) visible += 1;
    });
    const count = byId("chat-search-count");
    if (count) count.textContent = query ? `${visible} match${visible === 1 ? "" : "es"}` : "All messages";
  }

  function updateChatComposer() {
    if (!chatInput) return;
    const length = chatInput.value.length;
    const counter = byId("chat-char-count");
    const send = chatForm?.querySelector('button[type="submit"]');
    if (counter) {
      counter.textContent = `${length} / 1200`;
      counter.classList.toggle("near-limit", length > 1080);
    }
    if (send) send.disabled = length === 0 || length > 1200;
    chatInput.style.height = "auto";
    chatInput.style.height = `${Math.min(chatInput.scrollHeight, 112)}px`;
  }

  if (chatForm && chatInput) {
    chatForm.addEventListener("submit", event => {
      event.preventDefault();
      const body = chatInput.value.trim();
      if (!body || !socket.connected) return;
      const sendButton = chatForm.querySelector('button[type="submit"]');
      if (sendButton) sendButton.disabled = true;
      socket.emit("send_message", { body }, result => {
        if (result && result.ok) {
          chatInput.value = "";
          updateChatComposer();
          byId("chat-send-status").textContent = "Message sent";
        } else {
          toast(result?.error || "Message could not be sent.", "error");
          updateChatComposer();
        }
      });
    });

    chatInput.addEventListener("input", () => {
      updateChatComposer();
      if (socket.connected) socket.emit("typing", {});
    });
    chatInput.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.shiftKey) {
        event.preventDefault();
        chatForm.requestSubmit();
      }
    });
    updateChatComposer();
  }

  byId("chat-emoji-toggle")?.addEventListener("click", () => {
    const picker = byId("chat-emoji-picker");
    if (picker) picker.hidden = !picker.hidden;
  });
  document.querySelectorAll(".chat-emoji-option[data-emoji]").forEach(button => {
    button.addEventListener("click", () => {
      if (!chatInput) return;
      const emoji = button.dataset.emoji || "";
      const start = chatInput.selectionStart;
      const end = chatInput.selectionEnd;
      chatInput.setRangeText(emoji, start, end, "end");
      chatInput.focus();
      updateChatComposer();
      if (byId("chat-emoji-picker")) byId("chat-emoji-picker").hidden = true;
    });
  });
  byId("chat-search-toggle")?.addEventListener("click", () => {
    const panel = byId("chat-search-panel");
    if (!panel) return;
    panel.hidden = !panel.hidden;
    if (!panel.hidden) byId("chat-search-input")?.focus();
    else {
      if (byId("chat-search-input")) byId("chat-search-input").value = "";
      filterChatMessages();
    }
  });
  byId("chat-search-input")?.addEventListener("input", filterChatMessages);
  byId("chat-search-clear")?.addEventListener("click", () => {
    if (byId("chat-search-input")) byId("chat-search-input").value = "";
    filterChatMessages();
  });
  byId("chat-new-messages")?.addEventListener("click", () => {
    if (chatBox) chatBox.scrollTop = chatBox.scrollHeight;
    clearChatUnreadState();
  });
  chatBox?.addEventListener("scroll", () => {
    if (chatBox.scrollHeight - chatBox.scrollTop - chatBox.clientHeight < 40) {
      clearChatUnreadState();
    }
  });

  // Activity page search and filters.
  function filterActivity() {
    const search = byId("activity-search");
    const list = byId("activity-list");
    if (!list) return;
    const query = (search?.value || "").trim().toLowerCase();
    const activeFilter = document.querySelector("[data-activity-filter].active")?.dataset.activityFilter || "all";
    list.querySelectorAll("[data-activity-entry]").forEach(row => {
      const categoryMatch = activeFilter === "all" || row.dataset.category === activeFilter;
      const queryMatch = !query || row.textContent.toLowerCase().includes(query);
      row.hidden = !categoryMatch || !queryMatch;
    });
  }

  byId("activity-search")?.addEventListener("input", filterActivity);
  document.querySelectorAll("[data-activity-filter]").forEach(button => {
    button.addEventListener("click", () => {
      document.querySelectorAll("[data-activity-filter]").forEach(item => item.classList.toggle("active", item === button));
      filterActivity();
    });
  });

  // Explainable delivery intelligence: live snapshot + non-persistent what-if simulation.
  async function loadPulseInsights() {
    if (!byId("pulse-intelligence")) return;
    try {
      const data = await api(`/api/workspaces/${projectId}/pulse-insights`);
      const metrics = data.metrics || {};
      const setText = (id, value) => { if (byId(id)) byId(id).textContent = String(value); };
      setText("pulse-health-score", data.health_score ?? "—");
      setText("pulse-health-label", data.level || "Current status");
      setText("pulse-summary", data.summary || "No summary is available.");
      setText("pulse-active", metrics.active ?? 0);
      setText("pulse-completion", `${metrics.completion_pct ?? 0}%`);
      setText("pulse-completed-count", `${metrics.done ?? 0} of ${metrics.total ?? 0} tasks completed`);
      setText("pulse-stalled", metrics.stalled ?? 0);
      setText("pulse-unassigned", metrics.unassigned_high ?? 0);
      setText("pulse-updated", `Updated ${new Date(data.generated_at || Date.now()).toLocaleTimeString()}`);
      const ring = byId("pulse-health-ring");
      if (ring) {
        ring.style.setProperty("--pulse-score", String(Math.max(0, Math.min(100, Number(data.health_score) || 0))));
        ring.classList.toggle("watch", String(data.level || "").toLowerCase().includes("watch"));
        ring.classList.toggle("at-risk", String(data.level || "").toLowerCase().includes("risk"));
      }

      const recommendations = byId("pulse-recommendations");
      if (recommendations) {
        recommendations.replaceChildren();
        (data.recommendations || []).forEach(item => {
          const severity = item.severity || "low";
          const card = document.createElement("article");
          card.className = `pulse-recommendation pulse-recommendation-${severity}`;
          const icon = document.createElement("span");
          icon.className = "pulse-recommendation-icon";
          icon.textContent = severity === "high" ? "!" : severity === "medium" ? "↗" : "✓";
          const copy = document.createElement("div");
          copy.className = "pulse-rec-copy";
          const heading = document.createElement("b");
          heading.textContent = item.title || "Team signal";
          const detail = document.createElement("p");
          detail.textContent = item.detail || "Review this signal with your team.";
          copy.append(heading, detail);
          card.append(icon, copy);
          recommendations.append(card);
        });
        if (!recommendations.children.length) {
          const empty = document.createElement("p");
          empty.className = "pulse-empty";
          empty.textContent = "No recommendations right now.";
          recommendations.append(empty);
        }
      }

      const teamLoad = byId("pulse-team-load");
      if (teamLoad) {
        teamLoad.replaceChildren();
        (data.team_load || []).forEach(member => {
          const row = document.createElement("div");
          row.className = "pulse-load-row";
          const identity = document.createElement("div");
          identity.className = "pulse-load-identity";
          const avatar = document.createElement("span");
          avatar.className = "pulse-load-avatar";
          avatar.textContent = (member.username || "?").slice(0, 1).toUpperCase();
          const name = document.createElement("b");
          name.textContent = member.username || "Teammate";
          identity.append(avatar, name);
          const track = document.createElement("div");
          track.className = "pulse-load-track";
          const fill = document.createElement("i");
          fill.style.width = `${Math.max(0, Math.min(100, Number(member.load_percent) || 0))}%`;
          track.append(fill);
          const count = document.createElement("small");
          count.textContent = `${member.active_tasks || 0} active`;
          row.append(identity, track, count);
          teamLoad.append(row);
        });
        if (!teamLoad.children.length) {
          const empty = document.createElement("p");
          empty.className = "pulse-empty";
          empty.textContent = "No team workload data available.";
          teamLoad.append(empty);
        }
      }
    } catch (error) {
      if (byId("pulse-updated")) byId("pulse-updated").textContent = "Unable to load live signals";
      if (byId("pulse-summary")) byId("pulse-summary").textContent = error.message;
    }
  }

  const simulateButton = byId("pulse-simulate");
  simulateButton?.addEventListener("click", async () => {
    const taskId = byId("pulse-sim-task")?.value;
    const assigneeId = byId("pulse-sim-assignee")?.value ?? "";
    const resultBox = byId("pulse-sim-result");
    if (!taskId || !resultBox) {
      toast("Create an open task before running a simulation.", "error");
      return;
    }
    simulateButton.disabled = true;
    simulateButton.textContent = "Calculating…";
    try {
      const data = await api(`/api/workspaces/${projectId}/simulate-assignment`, {
        method: "POST",
        body: JSON.stringify({ task_id: Number(taskId), assignee_id: assigneeId || null })
      });
      pendingSimulation = { taskId: data.task.id, assigneeId: data.task.simulated_assignee_id };
      resultBox.hidden = false;
      resultBox.replaceChildren();
      const heading = document.createElement("b");
      heading.textContent = `Risk score ${data.baseline_risk} → ${data.projected_risk}`;
      const detail = document.createElement("p");
      detail.textContent = data.message;
      const assignment = document.createElement("small");
      assignment.textContent = `${data.task.title}: ${data.task.current_assignee} → ${data.task.simulated_assignee}`;
      resultBox.append(heading, detail, assignment);
      const applyButton = byId("pulse-apply-simulation");
      if (applyButton) applyButton.disabled = false;
    } catch (error) {
      pendingSimulation = null;
      resultBox.hidden = false;
      resultBox.textContent = error.message;
      if (byId("pulse-apply-simulation")) byId("pulse-apply-simulation").disabled = true;
    } finally {
      simulateButton.disabled = false;
      simulateButton.textContent = "Preview impact";
    }
  });

  byId("pulse-apply-simulation")?.addEventListener("click", async event => {
    const button = event.currentTarget;
    if (!pendingSimulation) return;
    button.disabled = true;
    button.textContent = "Applying…";
    try {
      await api(`/api/tasks/${pendingSimulation.taskId}`, {
        method: "PATCH",
        body: JSON.stringify({ assignee_id: pendingSimulation.assigneeId })
      });
      pendingSimulation = null;
      if (byId("pulse-sim-result")) byId("pulse-sim-result").textContent = "Reassignment saved. Live delivery signals are refreshing.";
      toast("Reassignment saved.");
      await loadPulseInsights();
    } catch (error) {
      toast(error.message, "error");
    } finally {
      button.textContent = "Apply reassignment";
      button.disabled = !pendingSimulation;
    }
  });

  // Host/container telemetry is only rendered on the activity page.
  async function refreshMetrics() {
    if (!byId("metric-time")) return;
    try {
      const response = await fetch("/api/metrics", { cache: "no-store" });
      if (!response.ok) throw new Error("metrics unavailable");
      const data = await response.json();
      if (byId("metric-cpu")) byId("metric-cpu").textContent = data.cpu_percent == null ? "N/A" : `${data.cpu_percent.toFixed(1)}%`;
      if (byId("metric-ram")) byId("metric-ram").textContent = data.ram_percent == null ? "N/A" : `${data.ram_percent.toFixed(1)}%`;
      if (byId("metric-disk")) byId("metric-disk").textContent = `${Number(data.disk_percent || 0).toFixed(1)}%`;
      byId("metric-time").textContent = new Date(data.timestamp).toLocaleTimeString();
    } catch {
      byId("metric-time").textContent = "offline";
    }
  }

  // Workspace-wide shared controls.
  byId("copy-code")?.addEventListener("click", async () => {
    const code = document.querySelector(".invite-box code")?.textContent || "";
    if (!code) return;
    try {
      await navigator.clipboard.writeText(code);
      toast("Invite code copied.");
    } catch {
      toast("Copy failed. Select the invite code manually.", "error");
    }
  });

  updateCounts();
  if (chatBox) chatBox.scrollTop = chatBox.scrollHeight;
  loadPulseInsights();
  if (byId("pulse-intelligence")) window.setInterval(loadPulseInsights, 30000);
  refreshMetrics();
  if (byId("metric-time")) window.setInterval(refreshMetrics, 15000);
  if (workspaceSection === "chat" && !document.hidden) {
    clearChatUnreadState();
  } else {
    updateChatUnreadBadge();
  }

window.addEventListener("storage", event => {
    if (event.key === unreadStorageKey) {
        unreadMessageCount = Number(event.newValue) || 0;
        updateChatUnreadBadge();
    }
});
})();
