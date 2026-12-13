/**
 * Production RAG Agent UI Master Orchestrator
 * High Performance Modular Architecture
 */
document.addEventListener('DOMContentLoaded', () => {
  'use strict';

  const RAG = window.RAG || {};

  // Sidebar Tabs Navigation
  const tabBtnDocs = document.getElementById('tab-btn-docs');
  const tabBtnHistory = document.getElementById('tab-btn-history');
  const tabBtnMemory = document.getElementById('tab-btn-memory');
  const tabBtnAgents = document.getElementById('tab-btn-agents');
  const panelDocs = document.getElementById('panel-docs');
  const panelHistory = document.getElementById('panel-history');
  const panelMemory = document.getElementById('panel-memory');
  const panelAgents = document.getElementById('panel-agents');
  const mobileSidebarToggle = document.getElementById('mobile-sidebar-toggle');
  const sidebarCloseBtn = document.getElementById('sidebar-close-btn');
  const sidebarBackdrop = document.getElementById('sidebar-backdrop');
  const tabMemoryBadge = document.getElementById('tab-memory-badge');

  function switchSidebarTab(tabName) {
    const user = API.getCurrentUser();
    const token = API.getAccessToken();
    const isSuperAdmin = Boolean(
      user && token && (user.role === 'super_admin' || user.role === 'superadmin' || user.role === 'super-admin')
    );
    const isAdminOrStaff = Boolean(
      user && token && (user.role === 'admin' || user.role === 'staff' || user.role === 'staffs' || isSuperAdmin)
    );

    if (tabName === 'rooms' || tabName === 'chats' || tabName === 'projects') {
      tabName = 'history';
    } else if (tabName === 'agents' && !isSuperAdmin) {
      tabName = 'history';
    } else if (tabName === 'memory' && !isAdminOrStaff) {
      tabName = 'history';
    }

    [tabBtnDocs, tabBtnHistory, tabBtnMemory, tabBtnAgents].forEach((b) => {
      b?.classList.remove('active');
      b?.setAttribute('aria-selected', 'false');
    });
    [panelDocs, panelHistory, panelMemory, panelAgents].forEach((p) => p?.classList.remove('active'));

    const activeBtn = document.getElementById(`tab-btn-${tabName}`);
    if (activeBtn) {
      activeBtn.classList.add('active');
      activeBtn.setAttribute('aria-selected', 'true');
      if (activeBtn.scrollIntoView) {
        activeBtn.scrollIntoView({ behavior: 'smooth', block: 'nearest', inline: 'nearest' });
      }
    }

    if (tabName === 'docs') {
      panelDocs?.classList.add('active');
      if (RAG.documents?.loadDocuments) RAG.documents.loadDocuments();
    } else if (tabName === 'memory') {
      panelMemory?.classList.add('active');
      if (RAG.memory?.loadMemoryDashboard) RAG.memory.loadMemoryDashboard();
    } else if (tabName === 'agents') {
      panelAgents?.classList.add('active');
      if (window.MultiAgent?.loadWorkflowsList) window.MultiAgent.loadWorkflowsList();
    } else {
      panelHistory?.classList.add('active');
      if (RAG.history?.loadConversations) RAG.history.loadConversations();
      if (RAG.state.currentRoomId && RAG.rooms?.loadRoomItems) {
        RAG.rooms.loadRoomItems(RAG.state.currentRoomId, 'projects');
      }
    }
  }

  tabBtnDocs?.addEventListener('click', () => switchSidebarTab('docs'));
  tabBtnHistory?.addEventListener('click', () => switchSidebarTab('history'));
  tabBtnMemory?.addEventListener('click', () => switchSidebarTab('memory'));
  tabBtnAgents?.addEventListener('click', () => switchSidebarTab('agents'));

  // Horizontal wheel scroll for sidebar tabs if they overflow
  const sidebarTabsContainer = document.querySelector('.sidebar-tabs');
  if (sidebarTabsContainer) {
    sidebarTabsContainer.addEventListener('wheel', (e) => {
      if (e.deltaY !== 0 && sidebarTabsContainer.scrollWidth > sidebarTabsContainer.clientWidth) {
        sidebarTabsContainer.scrollLeft += e.deltaY;
        e.preventDefault();
      }
    }, { passive: false });
  }

  // Mobile Drawer Navigation
  mobileSidebarToggle?.addEventListener('click', (e) => RAG.utils?.openMobileSidebar(e));
  sidebarCloseBtn?.addEventListener('click', (e) => RAG.utils?.closeMobileSidebar(e));
  sidebarBackdrop?.addEventListener('click', (e) => RAG.utils?.closeMobileSidebar(e));

  // Universal Modal Backdrop Click & Escape Key Dismissal for all Modals
  document.querySelectorAll('.modal-overlay').forEach((modal) => {
    modal.addEventListener('click', (e) => {
      if (e.target === modal) {
        if (modal.id === 'delete-confirm-modal' && RAG.utils?.closeConfirmModal) {
          RAG.utils.closeConfirmModal();
        } else {
          modal.classList.remove('active');
          modal.classList.remove('open');
        }
      }
    });
  });

  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') {
      const deleteModal = document.getElementById('delete-confirm-modal');
      if (deleteModal && deleteModal.classList.contains('active')) {
        if (RAG.utils?.closeConfirmModal) RAG.utils.closeConfirmModal();
        return;
      }
      document.querySelectorAll('.modal-overlay').forEach((modal) => {
        modal.classList.remove('active');
        modal.classList.remove('open');
      });
      if (RAG.utils?.closeMobileSidebar) RAG.utils.closeMobileSidebar();
    }
  });

  async function updateMemoryBadgeInitial() {
    try {
      const user = API.getCurrentUser();
      const token = API.getAccessToken();
      const isSuperAdmin = Boolean(
        user && token && (user.role === 'super_admin' || user.role === 'superadmin' || user.role === 'super-admin')
      );
      const isAdminOrStaff = Boolean(
        user && token && (user.role === 'admin' || user.role === 'staff' || user.role === 'staffs' || isSuperAdmin)
      );

      if (tabBtnAgents) {
        tabBtnAgents.style.display = isSuperAdmin ? 'inline-flex' : 'none';
      }

      if (!isAdminOrStaff) {
        if (tabBtnMemory) tabBtnMemory.style.display = 'none';
        if (tabMemoryBadge) tabMemoryBadge.textContent = '0';
        return;
      }
      if (tabBtnMemory) tabBtnMemory.style.display = 'inline-flex';
      const stats = await API.getMemoryStats();
      if (tabMemoryBadge) tabMemoryBadge.textContent = stats.active_memories || stats.total_memories || 0;
    } catch {
      // Handled gracefully on startup
    }
  }

  // Initialize Submodules & Confirm Dialog
  if (RAG.utils?.initConfirmModal) RAG.utils.initConfirmModal();
  if (RAG.auth?.init) RAG.auth.init();
  if (RAG.rooms?.init) RAG.rooms.init();
  if (RAG.documents?.init) RAG.documents.init();
  if (RAG.memory?.init) RAG.memory.init();
  if (RAG.evidence?.init) RAG.evidence.init();
  if (RAG.settings?.init) RAG.settings.init();
  if (RAG.history?.init) RAG.history.init();
  if (RAG.chat?.init) RAG.chat.init();
  if (RAG.views?.init) RAG.views.init();

  // Initial Boot Data Ingestion
  if (RAG.auth?.updateAuthUI) RAG.auth.updateAuthUI();
  if (RAG.settings?.loadSettings) RAG.settings.loadSettings();
  if (RAG.documents?.loadDocuments) RAG.documents.loadDocuments();
  if (RAG.views?.renderVaultViewCards) RAG.views.renderVaultViewCards();
  if (RAG.rooms?.loadRooms) {
    RAG.rooms.loadRooms();
  } else {
    const savedConv = localStorage.getItem('rag_active_conv_id');
    if (savedConv && RAG.history?.loadConversationMessages) {
      RAG.history.loadConversationMessages(savedConv);
    } else if (RAG.chat?.showWelcomeScreen) {
      RAG.chat.showWelcomeScreen();
    }
  }
  if (RAG.history?.loadConversations) RAG.history.loadConversations();
  updateMemoryBadgeInitial();


  RAG.app = {
    switchSidebarTab,
    switchView: RAG.views?.switchView,
  };
  window.switchSidebarTab = switchSidebarTab;
  if (RAG.views?.switchView) window.switchView = RAG.views.switchView;
});
