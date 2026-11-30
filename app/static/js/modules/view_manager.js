/**
 * Obsidian Synthetics — View Manager Module
 * Manages client-side transitions between Chat, Document Vault, Multi-Agent Orchestration,
 * and Mobile Evidence Drawer without page reloads.
 */
(function (global) {
  'use strict';

  global.RAG = global.RAG || {};
  const RAG = global.RAG;

  let currentView = 'chat'; // 'chat' | 'vault' | 'agents'

  function switchView(viewName) {
    if (!viewName) return;

    // Handle Evidence drawer special action
    if (viewName === 'evidence') {
      const innerWidth = typeof window !== 'undefined' && window.innerWidth !== undefined ? window.innerWidth : (global.innerWidth || 1200);
      const isDesktop = innerWidth >= 1200;

      if (isDesktop) {
        const evidencePanel = document.getElementById('evidence-panel');
        if (evidencePanel) {
          evidencePanel.classList.remove('workstation-right-collapsed');
          evidencePanel.style.display = 'flex';
        }
      } else {
        if (global.RAG.evidence?.openDrawer) {
          global.RAG.evidence.openDrawer();
        } else if (global.RAG.evidence?.openEvidenceModal && global.__citationsRegistry) {
          const keys = Object.keys(global.__citationsRegistry);
          if (keys.length > 0) {
            global.RAG.evidence.openEvidenceModal(keys[keys.length - 1], 0);
          } else {
            // Open empty drawer
            const drawer = document.getElementById('evidence-drawer');
            const backdrop = document.getElementById('evidence-drawer-backdrop');
            drawer?.classList.add('open');
            backdrop?.classList.add('open');
          }
        } else {
          const drawer = document.getElementById('evidence-drawer');
          const backdrop = document.getElementById('evidence-drawer-backdrop');
          drawer?.classList.add('open');
          backdrop?.classList.add('open');
        }
      }

      // Synchronize Mobile Bottom Nav Active States so [data-view="evidence"] is highlighted
      const navItems = document.querySelectorAll('.mobile-nav-item');
      navItems.forEach((item) => {
        const isTarget = item.getAttribute('data-view') === 'evidence';
        item.classList.toggle('active', isTarget);
      });
      return;
    }

    currentView = viewName;

    // Toggle view sections inside center workstation
    const viewSections = document.querySelectorAll('.app-view');
    viewSections.forEach((sec) => {
      sec.classList.remove('active');
      sec.style.display = 'none';
    });

    const targetSection = document.getElementById(`view-${viewName}`);
    if (targetSection) {
      targetSection.style.display = 'flex';
      targetSection.classList.add('active');
    }

    // Synchronize Mobile Bottom Nav Active States
    const navItems = document.querySelectorAll('.mobile-nav-item');
    navItems.forEach((item) => {
      const isTarget = item.getAttribute('data-view') === viewName;
      item.classList.toggle('active', isTarget);
    });

    // Lazy load data for selected view
    if (viewName === 'vault') {
      renderVaultViewCards();
      if (RAG.documents?.loadDocuments) {
        RAG.documents.loadDocuments();
      }
    } else if (viewName === 'agents') {
      syncAgentsViewLogs();
      if (global.MultiAgent?.loadWorkflowsList) {
        global.MultiAgent.loadWorkflowsList();
      }
    }
  }

  function renderVaultViewCards() {
    const vaultGrid = document.getElementById('vault-docs-grid');
    const docsList = document.getElementById('docs-list');
    const vaultTotalCount = document.getElementById('vault-total-count');

    if (vaultGrid && docsList) {
      // Synchronize cards from docs-list or show current state
      const docCards = docsList.querySelectorAll('.doc-card');
      if (docCards.length > 0) {
        vaultGrid.innerHTML = '';
        docCards.forEach((card) => {
          const clone = card.cloneNode(true);
          vaultGrid.appendChild(clone);
        });
      } else if (!docsList.querySelector('.docs-loader-container')) {
        vaultGrid.innerHTML = `
          <div style="grid-column: 1 / -1; text-align: center; padding: 48px 16px; color: var(--text-muted);">
            <span style="font-size: 32px; display: block; margin-bottom: 8px;">📁</span>
            <p>No documents uploaded in this workspace yet. Drag and drop files above to index.</p>
          </div>
        `;
      }
      const countEl = document.getElementById('docs-count');
      if (countEl && vaultTotalCount) {
        vaultTotalCount.textContent = countEl.textContent;
      }
    }
  }

  function syncAgentsViewLogs() {
    const modalLogs = document.getElementById('agent-logs-console');
    const viewLogs = document.getElementById('agents-view-console');
    if (modalLogs && viewLogs && modalLogs.children.length > 0) {
      viewLogs.innerHTML = modalLogs.innerHTML;
    }
  }

  function initViewListeners() {
    // 1. Mobile Bottom Nav clicks
    const bottomNav = document.getElementById('mobile-bottom-nav');
    if (bottomNav) {
      bottomNav.querySelectorAll('.mobile-nav-item').forEach((btn) => {
        btn.addEventListener('click', (e) => {
          e.preventDefault();
          const targetView = btn.getAttribute('data-view');
          switchView(targetView);
        });
      });
    }

    // 2. Generic data-view-target triggers
    document.querySelectorAll('[data-view-target]').forEach((el) => {
      el.addEventListener('click', (e) => {
        e.preventDefault();
        const targetView = el.getAttribute('data-view-target');
        switchView(targetView);
      });
    });

    // 3. Vault Dropzone Trigger
    const vaultDropzone = document.getElementById('vault-dropzone');
    const vaultFileInput = document.getElementById('vault-file-input');
    const vaultUploadTrigger = document.getElementById('vault-upload-trigger-btn');
    const sidebarFileInput = document.getElementById('file-input');

    if (vaultDropzone && sidebarFileInput) {
      vaultDropzone.addEventListener('click', () => {
        sidebarFileInput.click();
      });
      vaultDropzone.addEventListener('dragover', (e) => {
        e.preventDefault();
        vaultDropzone.classList.add('dragover');
      });
      vaultDropzone.addEventListener('dragleave', () => {
        vaultDropzone.classList.remove('dragover');
      });
      vaultDropzone.addEventListener('drop', (e) => {
        e.preventDefault();
        vaultDropzone.classList.remove('dragover');
        if (e.dataTransfer?.files?.length && RAG.documents?.handleFiles) {
          RAG.documents.handleFiles(e.dataTransfer.files);
        }
      });
    }

    if (vaultUploadTrigger && sidebarFileInput) {
      vaultUploadTrigger.addEventListener('click', () => {
        sidebarFileInput.click();
      });
    }

    // 4. Vault Refresh Button
    const vaultRefreshBtn = document.getElementById('vault-refresh-btn');
    if (vaultRefreshBtn) {
      vaultRefreshBtn.addEventListener('click', () => {
        if (RAG.documents?.loadDocuments) {
          RAG.documents.loadDocuments();
        }
      });
    }

    // 5. Agents View Launch Button & Presets
    const agentsLaunchBtn = document.getElementById('agents-view-launch-btn');
    const agentsGoalInput = document.getElementById('agents-view-goal-input');
    const modalLaunchBtn = document.getElementById('agent-launch-btn');
    const modalGoalInput = document.getElementById('agent-goal-input');

    if (agentsLaunchBtn && modalLaunchBtn) {
      agentsLaunchBtn.addEventListener('click', () => {
        if (agentsGoalInput && modalGoalInput) {
          modalGoalInput.value = agentsGoalInput.value;
        }
        // Open modal or trigger workflow
        const agentModal = document.getElementById('agent-modal');
        agentModal?.classList.add('active');
        modalLaunchBtn.click();
      });
    }

    const agentsOpenModalBtn = document.getElementById('agents-open-modal-btn');
    if (agentsOpenModalBtn) {
      agentsOpenModalBtn.addEventListener('click', () => {
        const agentModal = document.getElementById('agent-modal');
        agentModal?.classList.add('active');
      });
    }
  }

  RAG.views = {
    switchView,
    getCurrentView: () => currentView,
    renderVaultViewCards,
    syncAgentsViewLogs,
    init: initViewListeners,
  };

  global.switchView = switchView;
})(window);
