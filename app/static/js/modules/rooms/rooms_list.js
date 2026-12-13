/**
 * Silent Workspace Resolution, Project List Rendering & Scoping
 */
(function (global) {
  'use strict';

  global.RAG = global.RAG || {};
  const RAG = global.RAG;
  RAG.rooms = RAG.rooms || {};

  async function ensureDefaultRoom() {
    if (RAG.state.currentRoomId) return RAG.state.currentRoomId;
    const currentUser = API.getCurrentUser();
    if (!currentUser) return null;

    try {
      const existing = await API.getRooms();
      RAG.state.rooms = existing || [];
      if (RAG.state.rooms.length > 0) {
        RAG.state.currentRoomId = RAG.state.rooms[0].id;
        API.setActiveRoomId(RAG.state.currentRoomId);
        return RAG.state.currentRoomId;
      }
      const created = await API.createRoom('Default Workspace', 'Primary workspace', false);
      if (created && created.id) {
        RAG.state.rooms = [created];
        RAG.state.currentRoomId = created.id;
        RAG.state.currentRoom = created;
        API.setActiveRoomId(created.id);
        return created.id;
      }
    } catch (err) {
      console.warn('Could not auto-resolve default workspace:', err);
    }
    return null;
  }

  async function loadRooms() {
    const projectsList = document.getElementById('projects-list');
    const currentUser = API.getCurrentUser();

    if (!currentUser) {
      RAG.state.rooms = [];
      RAG.state.currentRoomId = null;
      RAG.state.currentRoom = null;
      RAG.state.activeProjectId = null;
      if (projectsList) {
        projectsList.innerHTML = '<div class="sidebar-muted-empty">Sign in to manage projects.</div>';
      }
      if (RAG.chat?.showWelcomeScreen) RAG.chat.showWelcomeScreen();
      return;
    }

    try {
      const data = await API.getRooms();
      RAG.state.rooms = data || [];

      if (RAG.state.rooms.length === 0) {
        RAG.state.currentRoomId = null;
        RAG.state.currentRoom = null;
        API.setActiveRoomId(null);
        const convTitle = document.getElementById('conv-title');
        const convSubtitle = document.getElementById('conv-subtitle');
        if (convTitle && !RAG.state.currentConversationId) convTitle.textContent = 'RAG Agent';
        if (convSubtitle && !RAG.state.activeProjectId) convSubtitle.textContent = '';
        if (projectsList) {
          projectsList.innerHTML = '<div class="sidebar-muted-empty">No projects yet.</div>';
        }
        const savedConv = localStorage.getItem('rag_active_conv_id');
        if (savedConv && RAG.history?.loadConversationMessages) {
          await RAG.history.loadConversationMessages(savedConv);
        } else if (RAG.chat?.showWelcomeScreen) {
          RAG.chat.showWelcomeScreen();
        }
        return;
      }

      const urlParams = new URLSearchParams(window.location.search);
      const targetRoomId = urlParams.get('room') || API.getActiveRoomId();
      const matchedRoom = RAG.state.rooms.find((r) => r.id === targetRoomId);

      if (matchedRoom) {
        await selectRoom(matchedRoom.id, false);
      } else {
        await selectRoom(RAG.state.rooms[0].id, false);
      }
    } catch (err) {
      console.error('Failed to resolve workspace:', err);
    }
  }

  function renderRoomsList() {
    // Room cards removed from minimal sidebar; projects & chats are rendered directly.
  }

  async function selectRoom(roomId) {
    RAG.state.currentRoomId = roomId;
    API.setActiveRoomId(roomId);

    const convTitle = document.getElementById('conv-title');
    const convSubtitle = document.getElementById('conv-subtitle');

    try {
      const room = await API.getRoom(roomId);
      RAG.state.currentRoom = room;

      await loadRoomItems(roomId, 'projects');

      const urlParams = new URLSearchParams(window.location.search);
      const urlConvId = urlParams.get('conv');
      const storedConvId = localStorage.getItem('rag_active_conv_id');
      const convToLoad = urlConvId || storedConvId || room.active_conversation_id;

      if (convToLoad) {
        RAG.state.currentConversationId = convToLoad;
        localStorage.setItem('rag_active_conv_id', convToLoad);
        if (RAG.history?.loadConversationMessages) {
          await RAG.history.loadConversationMessages(convToLoad);
        } else if (RAG.chat?.loadConversationMessages) {
          await RAG.chat.loadConversationMessages(convToLoad);
        }
      } else {
        RAG.state.currentConversationId = null;
        localStorage.removeItem('rag_active_conv_id');
        if (convTitle) convTitle.textContent = 'RAG Agent';
        if (convSubtitle && !RAG.state.activeProjectId) convSubtitle.textContent = '';
        if (RAG.chat?.showWelcomeScreen) RAG.chat.showWelcomeScreen();
      }

      if (RAG.history?.loadConversations) RAG.history.loadConversations();
    } catch (err) {
      console.error('Error fetching workspace details:', err);
    }
  }

  async function loadRoomItems(roomId) {
    if (!roomId) return;
    try {
      const data = await API.getRoomItems(roomId, 'projects');
      RAG.state.roomItems = data.items || [];
      renderRoomItemsList(data);
    } catch (err) {
      console.warn('Failed to load projects:', err);
    }
  }

  function renderRoomItemsList(data) {
    const projectsList = document.getElementById('projects-list');
    if (!projectsList) return;

    const projects = (data.items || []).filter((item) => item.item_type === 'project');

    if (projects.length === 0) {
      projectsList.innerHTML = '<div class="sidebar-muted-empty">No projects yet.</div>';
      return;
    }

    projectsList.innerHTML = projects
      .map((item) => {
        const isActive = RAG.state.activeProjectId === item.id;
        const isAppRequest = item.request_type === 'app_creation' || item.communication_channel;
        const icon = isAppRequest ? '📱' : '📁';
        const statusText = isAppRequest
          ? (item.communication_channel || 'App')
          : (item.status || 'active');
        const safeTitle = RAG.utils.escapeHtml(item.title);
        const jsTitle = safeTitle.replace(/'/g, "\\'");

        return `
          <div class="sidebar-project-row ${isActive ? 'active' : ''}" onclick="window.selectRoomSubItem('project', '${item.id}', '${jsTitle}')" title="${safeTitle}">
            <div class="sidebar-project-main">
              <span class="sidebar-project-icon" aria-hidden="true">${icon}</span>
              <span class="sidebar-project-name">${safeTitle}</span>
            </div>
            <div class="sidebar-project-actions">
              <span class="sidebar-project-status">${RAG.utils.escapeHtml(statusText)}</span>
              <button type="button" class="sidebar-icon-btn" onclick="event.stopPropagation(); window.openInitiateCallModal('${item.id}')" title="Initiate Call with Transcripts" aria-label="Initiate Call">📞</button>
              <button type="button" class="sidebar-icon-btn danger" onclick="event.stopPropagation(); window.deleteProject('${RAG.state.currentRoomId}', '${item.id}')" title="Delete Project" aria-label="Delete Project">✕</button>
            </div>
          </div>
        `;
      })
      .join('');
  }

  function selectRoomSubItem(itemType, id, title) {
    if (itemType === 'project') {
      if (RAG.state.activeProjectId === id) {
        clearActiveProjectScope();
        return;
      }

      RAG.state.activeProjectId = id;
      RAG.state.activeProjectName = title;

      const pill = document.getElementById('sidebar-active-project-pill');
      const label = document.getElementById('active-project-name');
      if (pill && label) {
        pill.style.display = 'flex';
        label.textContent = title;
      }

      const convSubtitle = document.getElementById('conv-subtitle');
      if (convSubtitle) convSubtitle.textContent = `Project: ${title}`;

      renderRoomItemsList({ items: RAG.state.roomItems || [] });
      RAG.utils.showToast(`Scoped to project: "${title}"`, 'info');
      if (RAG.history?.loadConversations) RAG.history.loadConversations();
    } else if (itemType === 'chat') {
      RAG.state.currentConversationId = id;
      localStorage.setItem('rag_active_conv_id', id);
      const url = new URL(window.location);
      url.searchParams.set('conv', id);
      window.history.replaceState({}, '', url);
      if (RAG.history?.loadConversationMessages) {
        RAG.history.loadConversationMessages(id);
      } else if (RAG.chat?.loadConversationMessages) {
        RAG.chat.loadConversationMessages(id);
      }
    }
  }

  function clearActiveProjectScope() {
    RAG.state.activeProjectId = null;
    RAG.state.activeProjectName = null;
    const pill = document.getElementById('sidebar-active-project-pill');
    if (pill) pill.style.display = 'none';

    const convSubtitle = document.getElementById('conv-subtitle');
    if (convSubtitle) convSubtitle.textContent = '';

    renderRoomItemsList({ items: RAG.state.roomItems || [] });
    if (RAG.history?.loadConversations) RAG.history.loadConversations();
  }

  async function openCompactMemoryModal() {
    const modal = document.getElementById('compact-memory-modal');
    if (!modal) return;
    modal.classList.add('active');

    const evalRawTokens = document.getElementById('eval-raw-tokens');
    const evalCompactTokens = document.getElementById('eval-compact-tokens');
    const evalTokensSaved = document.getElementById('eval-tokens-saved');
    const evalReadinessScore = document.getElementById('eval-readiness-score');
    const evalSynthesis = document.getElementById('eval-compact-synthesis');
    const evalStmCount = document.getElementById('eval-stm-count');
    const evalLtmCount = document.getElementById('eval-ltm-count');
    const evalStmList = document.getElementById('eval-stm-list');
    const evalLtmList = document.getElementById('eval-ltm-list');

    try {
      const data = await API.getCompactMemoryEval(RAG.state.currentRoomId, RAG.state.activeProjectId);

      if (evalRawTokens) evalRawTokens.textContent = `${data.raw_estimated_tokens || 0} tok`;
      if (evalCompactTokens) evalCompactTokens.textContent = `${data.compact_tokens || 0} tok`;
      if (evalTokensSaved) evalTokensSaved.textContent = `${data.tokens_saved_percent || 0}%`;
      if (evalReadinessScore) evalReadinessScore.textContent = `${Math.round((data.readiness_score || 0.5) * 100)}%`;
      if (evalSynthesis) evalSynthesis.textContent = data.compact_synthesis || 'Standard verified context.';

      if (evalStmCount) evalStmCount.textContent = `${data.short_term_count || 0} items`;
      if (evalLtmCount) evalLtmCount.textContent = `${data.long_term_count || 0} items`;

      if (evalStmList) {
        if (!data.short_term_items || data.short_term_items.length === 0) {
          evalStmList.innerHTML = `<div style="font-size: 0.74rem; color: var(--text-muted); padding: 4px;">No short-term inquiries recorded yet.</div>`;
        } else {
          evalStmList.innerHTML = data.short_term_items
            .map(
              (i) => `
              <div style="background: var(--bg-secondary); border: 1px solid var(--border-color); border-radius: 4px; padding: 6px 10px; font-size: 0.74rem;">
                <div style="display: flex; justify-content: space-between; margin-bottom: 2px;">
                  <strong style="color: #818cf8;">${RAG.utils.escapeHtml(i.meaning_intent)}</strong>
                  <span style="font-size: 0.65rem; color: var(--text-muted);">${i.age_hours}h ago</span>
                </div>
                <div style="color: var(--text-secondary);">${RAG.utils.escapeHtml(i.compact_content)}</div>
              </div>
            `
            )
            .join('');
        }
      }

      if (evalLtmList) {
        if (!data.long_term_items || data.long_term_items.length === 0) {
          evalLtmList.innerHTML = `<div style="font-size: 0.74rem; color: var(--text-muted); padding: 4px;">No enduring constraints or preferences stored yet.</div>`;
        } else {
          evalLtmList.innerHTML = data.long_term_items
            .map(
              (i) => `
              <div style="background: var(--bg-secondary); border: 1px solid var(--border-color); border-radius: 4px; padding: 6px 10px; font-size: 0.74rem;">
                <div style="display: flex; justify-content: space-between; margin-bottom: 2px;">
                  <strong style="color: #34d399;">${RAG.utils.escapeHtml(i.meaning_intent)}</strong>
                  <span style="font-size: 0.65rem; color: var(--text-muted);">${i.age_hours}h ago</span>
                </div>
                <div style="color: var(--text-secondary);">${RAG.utils.escapeHtml(i.compact_content)}</div>
              </div>
            `
            )
            .join('');
        }
      }
    } catch (err) {
      RAG.utils.showToast(err.message || 'Failed to evaluate compact memory', 'error');
    }
  }

  function renderRoomReferences() {
    // Deprecated room-context-banner drawer; no-op.
  }

  RAG.rooms.ensureDefaultRoom = ensureDefaultRoom;
  RAG.rooms.loadRooms = loadRooms;
  RAG.rooms.renderRoomsList = renderRoomsList;
  RAG.rooms.selectRoom = selectRoom;
  RAG.rooms.loadRoomItems = loadRoomItems;
  RAG.rooms.selectRoomSubItem = selectRoomSubItem;
  RAG.rooms.clearActiveProjectScope = clearActiveProjectScope;
  RAG.rooms.openCompactMemoryModal = openCompactMemoryModal;
  RAG.rooms.renderRoomReferences = renderRoomReferences;
  window.selectRoomSubItem = selectRoomSubItem;
  window.clearActiveProjectScope = clearActiveProjectScope;
  window.openCompactMemoryModal = openCompactMemoryModal;
})(window);
