/**
 * Realtime Proof Evidence Inspector Modal & Dual-Mode Workstation Controller
 * Dual-Mode: Persistent Desktop Column (>=1200px) & Mobile Sliding Drawer (<1200px)
 */
(function (global) {
  'use strict';

  global.RAG = global.RAG || {};
  const RAG = global.RAG;

  let activeEvidenceState = {
    docId: null,
    filename: '',
    currentPage: 1,
    totalPages: 1,
    chunkId: null,
    query: '',
    viewMode: 'split', // 'split' | 'highlights' | 'document'
    allCitations: [],
    activeCitationIndex: 0,
  };

  function updateEvidenceViewMode(mode) {
    const citationModalBody = document.getElementById('citation-modal-body');
    const evidencePanelBody = document.getElementById('evidence-panel-body');
    const evidenceDrawerBody = document.getElementById('evidence-drawer-body');

    activeEvidenceState.viewMode = mode;
    const allBodies = [citationModalBody, evidencePanelBody, evidenceDrawerBody].filter(Boolean);

    allBodies.forEach((body) => {
      body.classList.remove('view-split', 'view-highlights', 'view-document');
      body.classList.add(`view-${mode}`);

      const linesPane = body.querySelector('.evidence-lines-pane');
      const docPane = body.querySelector('.evidence-doc-pane');

      if (mode === 'document') {
        if (linesPane) {
          linesPane.style.setProperty('display', 'none', 'important');
        }
        if (docPane) {
          docPane.style.setProperty('display', 'flex', 'important');
          docPane.style.setProperty('flex', '1 1 100%', 'important');
          docPane.style.setProperty('width', '100%', 'important');
          docPane.style.setProperty('height', '100%', 'important');
          docPane.style.setProperty('min-height', '100%', 'important');
          docPane.style.setProperty('max-height', 'none', 'important');
          const iframe = docPane.querySelector('iframe, .evidence-pdf-frame');
          if (iframe) {
            iframe.style.setProperty('display', 'block', 'important');
            iframe.style.setProperty('width', '100%', 'important');
            iframe.style.setProperty('height', '100%', 'important');
            iframe.style.setProperty('min-height', '100%', 'important');
          }
        }
      } else if (mode === 'highlights') {
        if (linesPane) {
          linesPane.style.setProperty('display', 'flex', 'important');
          linesPane.style.setProperty('flex', '1 1 100%', 'important');
          linesPane.style.setProperty('width', '100%', 'important');
          linesPane.style.setProperty('height', '100%', 'important');
          linesPane.style.setProperty('min-height', '100%', 'important');
          linesPane.style.setProperty('max-height', 'none', 'important');
        }
        if (docPane) {
          docPane.style.setProperty('display', 'none', 'important');
        }
      } else if (mode === 'split') {
        if (linesPane) {
          linesPane.style.setProperty('display', 'flex', 'important');
          linesPane.style.setProperty('flex', '1 1 50%', 'important');
          linesPane.style.setProperty('width', '100%', 'important');
          linesPane.style.setProperty('height', '50%', 'important');
          linesPane.style.setProperty('max-height', '50%', 'important');
        }
        if (docPane) {
          docPane.style.setProperty('display', 'flex', 'important');
          docPane.style.setProperty('flex', '1 1 50%', 'important');
          docPane.style.setProperty('width', '100%', 'important');
          docPane.style.setProperty('height', '50%', 'important');
          docPane.style.setProperty('max-height', '50%', 'important');
          const iframe = docPane.querySelector('iframe, .evidence-pdf-frame');
          if (iframe) {
            iframe.style.setProperty('display', 'block', 'important');
            iframe.style.setProperty('width', '100%', 'important');
            iframe.style.setProperty('height', '100%', 'important');
            iframe.style.setProperty('min-height', '100%', 'important');
          }
        }
      }
    });

    document.querySelectorAll('.evidence-tab-btn').forEach((btn) => {
      btn.classList.remove('active');
    });

    if (mode === 'split') {
      document.querySelectorAll('#evidence-tab-split, [data-evidence-tab="split"]').forEach((btn) => btn.classList.add('active'));
    } else if (mode === 'highlights') {
      document.querySelectorAll('#evidence-tab-highlights, [data-evidence-tab="highlights"]').forEach((btn) => btn.classList.add('active'));
    } else if (mode === 'document') {
      document.querySelectorAll('#evidence-tab-document, [data-evidence-tab="document"]').forEach((btn) => btn.classList.add('active'));
    }
  }

  function openDrawer() {
    const drawer = document.getElementById('evidence-drawer');
    const backdrop = document.getElementById('evidence-drawer-backdrop');
    drawer?.classList.add('open');
    backdrop?.classList.add('open');
  }

  function closeDrawer() {
    const drawer = document.getElementById('evidence-drawer');
    const backdrop = document.getElementById('evidence-drawer-backdrop');
    drawer?.classList.remove('open');
    backdrop?.classList.remove('open');
  }

  async function fetchAndRenderEvidence(docId, page, chunkId, query) {
    const citationModalBody = document.getElementById('citation-modal-body');
    const evidencePanelBody = document.getElementById('evidence-panel-body');
    const evidenceDrawerBody = document.getElementById('evidence-drawer-body');

    const evidencePageDisplay = document.getElementById('evidence-page-display');
    const drawerPageDisplay = document.getElementById('drawer-page-display');
    const evidencePrevPageBtn = document.getElementById('evidence-prev-page-btn');
    const drawerPrevPageBtn = document.getElementById('drawer-prev-page-btn');
    const evidenceNextPageBtn = document.getElementById('evidence-next-page-btn');
    const drawerNextPageBtn = document.getElementById('drawer-next-page-btn');
    const evidenceOpenFileBtn = document.getElementById('evidence-open-file-btn');
    const drawerOpenFileBtn = document.getElementById('drawer-open-file-btn');
    const evidenceMetaText = document.getElementById('evidence-meta-text');
    const drawerMetaText = document.getElementById('drawer-meta-text');

    if (!docId) return;

    const loadingHtml = `
      <div class="evidence-loading-spinner" style="display: flex; align-items: center; justify-content: center; gap: 8px; padding: 40px; color: var(--accent-cyan); font-size: 13px;">
        <span>⚡</span>
        <span>Loading document evidence from page ${page}...</span>
      </div>
    `;

    [citationModalBody, evidencePanelBody, evidenceDrawerBody].forEach((target) => {
      if (target) target.innerHTML = loadingHtml;
    });

    try {
      const data = await API.getDocumentEvidence(docId, page, chunkId, query);
      activeEvidenceState.currentPage = data.page;
      activeEvidenceState.totalPages = data.total_pages || 1;

      const pageText = `Page ${data.page} / ${data.total_pages || 1}`;
      if (evidencePageDisplay) evidencePageDisplay.textContent = pageText;
      if (drawerPageDisplay) drawerPageDisplay.textContent = pageText;

      const isFirstPage = data.page <= 1;
      const isLastPage = data.page >= data.total_pages;

      [evidencePrevPageBtn, drawerPrevPageBtn].forEach((btn) => {
        if (btn) btn.disabled = isFirstPage;
      });
      [evidenceNextPageBtn, drawerNextPageBtn].forEach((btn) => {
        if (btn) btn.disabled = isLastPage;
      });

      const token = API.getAccessToken();
      const tokenParam = token ? `?token=${encodeURIComponent(token)}` : '';
      const baseFileUrl = `/api/documents/${data.document_id}/file${tokenParam}#page=${data.page || 1}`;
      const livePdfUrl = `${baseFileUrl}&view=FitH`;

      if (evidenceOpenFileBtn) {
        evidenceOpenFileBtn.href = baseFileUrl;
        evidenceOpenFileBtn.style.display = 'inline-flex';
      }
      if (drawerOpenFileBtn) {
        drawerOpenFileBtn.href = baseFileUrl;
        drawerOpenFileBtn.style.display = 'inline-flex';
      }

      const activeCit = activeEvidenceState.allCitations?.[activeEvidenceState.activeCitationIndex] || {};
      const lineStr = (activeCit.start_line != null && activeCit.end_line != null)
        ? ` • Lines ${activeCit.start_line}-${activeCit.end_line}`
        : '';
      const secStr = activeCit.section ? ` • § ${activeCit.section}` : '';
      const metaStr = `Page ${data.page} of ${data.total_pages || 1}${lineStr}${secStr} • Chunk ${data.chunk_id || 'N/A'}`;
      if (evidenceMetaText) evidenceMetaText.textContent = metaStr;
      if (drawerMetaText) drawerMetaText.textContent = metaStr;

      const matchedLines = (data.highlight_lines || []).filter((l) => l.is_match);
      const matchCount = matchedLines.length;

      const linesHtml = (data.highlight_lines || [])
        .map((l) => {
          const matchClass = l.is_match ? 'matched-line' : '';
          // Clean carriage returns, form feeds, or control characters to prevent overlapping text in pre-wrap
          const cleanText = (l.text || ' ').replace(/\r\n?|\r|\f/g, ' ').replace(/[\x00-\x08\x0B\x0C\x0E-\x1F]/g, '');
          let displayText = RAG.utils.escapeHtml(cleanText);

          if (l.is_match && query) {
            const tokens = query.toLowerCase().match(/\w{4,}/g) || [];
            tokens.forEach((tok) => {
              try {
                const escapedTok = tok.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
                const regex = new RegExp(`(${escapedTok})`, 'gi');
                displayText = displayText.replace(regex, '<mark>$1</mark>');
              } catch (_) {}
            });
          }

          return `
            <div class="doc-line-row ${matchClass}" id="doc-line-${l.line_number}">
              <span class="line-num doc-line-num">${l.line_number}</span>
              <span class="line-text doc-line-text">${displayText}</span>
            </div>
          `;
        })
        .join('');

      const leftPaneHtml = `
        <div class="evidence-lines-pane">
          <div class="evidence-pane-banner">
            <div class="evidence-pane-banner-left">
              <span>🎯</span>
              <span>${matchCount > 0 ? `${matchCount} matched line(s) on Page ${data.page}` : `Page ${data.page} Source Lines`}</span>
            </div>
            ${
              matchCount > 0
                ? `<button type="button" class="evidence-jump-btn" onclick="document.querySelectorAll('.matched-line').forEach(el => el.scrollIntoView({ behavior: 'smooth', block: 'center' }))">⚡ Jump to Match</button>`
                : ''
            }
          </div>
          <div class="evidence-lines-scroll" id="evidence-lines-container">
            ${linesHtml || '<div style="padding: 20px; color: var(--text-muted);">No text extracted on this page.</div>'}
          </div>
        </div>
      `;

      const isPdf = (data.file_type || '').toLowerCase().includes('pdf') || data.filename.toLowerCase().endsWith('.pdf');
      const rightPaneHtml = `
        <div class="evidence-doc-pane">
          ${
            isPdf
              ? `<iframe src="${livePdfUrl}" class="evidence-pdf-frame" title="Live Document Proof"></iframe>`
              : `
              <div class="evidence-fallback-message" style="display: flex; flex-direction: column; align-items: center; justify-content: center; height: 100%; padding: 24px; text-align: center;">
                <span style="font-size: 2rem; margin-bottom: 8px;">📄</span>
                <strong>Document Preview: ${RAG.utils.escapeHtml(data.filename)}</strong>
                <p style="font-size: 0.8rem; max-width: 320px; color: var(--text-muted); margin: 6px 0 12px;">Use the Highlighted Source Lines pane for exact matched line attribution.</p>
                <a href="${baseFileUrl}" target="_blank" class="btn btn-primary" style="font-size: 0.78rem; padding: 6px 12px; background: var(--accent-gradient); color: #070a13; border: none; border-radius: 6px; text-decoration: none;">Open Full Document</a>
              </div>
            `
          }
        </div>
      `;

      const combinedHtml = leftPaneHtml + rightPaneHtml;

      [citationModalBody, evidencePanelBody, evidenceDrawerBody].forEach((target) => {
        if (target) {
          target.innerHTML = combinedHtml;
        }
      });

      updateEvidenceViewMode(activeEvidenceState.viewMode);

      setTimeout(() => {
        [evidencePanelBody, evidenceDrawerBody, citationModalBody].forEach((target) => {
          const firstMatch = target?.querySelector('.matched-line');
          if (firstMatch) {
            firstMatch.scrollIntoView({ behavior: 'smooth', block: 'center' });
          }
        });
      }, 150);
    } catch (err) {
      const errorHtml = `
        <div style="padding: 30px; text-align: center; color: var(--status-failed);">
          <p>Failed to load realtime document evidence: ${RAG.utils.escapeHtml(err.message)}</p>
        </div>
      `;
      [citationModalBody, evidencePanelBody, evidenceDrawerBody].forEach((target) => {
        if (target) target.innerHTML = errorHtml;
      });
    }
  }

  function renderEvidenceInspector(c, allCitations, query, activeIndex = 0) {
    const isDesktop = window.innerWidth >= 1200;

    activeEvidenceState.docId = c.document_id;
    activeEvidenceState.filename = c.filename;
    activeEvidenceState.currentPage = c.page || 1;
    activeEvidenceState.chunkId = c.chunk_id;
    activeEvidenceState.query = query || RAG.state.lastUserQuery || '';
    activeEvidenceState.allCitations = Array.isArray(allCitations) && allCitations.length > 0 ? allCitations : [c];
    activeEvidenceState.activeCitationIndex = activeIndex;

    const matchPct = Math.round((c.relevance_score || 0) * 100);
    const scoreText = `${matchPct}% match`;

    // 1. Update Desktop Panel Header
    const evidenceFilename = document.getElementById('evidence-filename');
    const evidenceScoreBadge = document.getElementById('evidence-score-badge');
    const evidenceMetaText = document.getElementById('evidence-meta-text');
    const evidencePanel = document.getElementById('evidence-panel');

    if (evidenceFilename) evidenceFilename.textContent = c.filename;
    if (evidenceScoreBadge) {
      evidenceScoreBadge.textContent = scoreText;
      evidenceScoreBadge.style.display = 'inline-flex';
      evidenceScoreBadge.className = `evidence-score-pill ${matchPct >= 70 ? '' : matchPct >= 50 ? 'score-mid' : 'score-low'}`;
    }
    const locParts = [`Page ${c.page || 1}`];
    if (c.start_line != null && c.end_line != null) {
      locParts.push(`Lines ${c.start_line}-${c.end_line}`);
    }
    if (c.section) {
      locParts.push(`§ ${c.section}`);
    }
    locParts.push(`Chunk ${c.chunk_id || 'N/A'}`);
    const citMetaText = locParts.join(' • ');

    if (evidenceMetaText) {
      evidenceMetaText.textContent = citMetaText;
    }

    // 2. Update Mobile Drawer Header
    const drawerFilename = document.getElementById('drawer-filename');
    const drawerScoreBadge = document.getElementById('drawer-score-badge');
    const drawerMetaText = document.getElementById('drawer-meta-text');

    if (drawerFilename) drawerFilename.textContent = c.filename;
    if (drawerScoreBadge) {
      drawerScoreBadge.textContent = scoreText;
      drawerScoreBadge.style.display = 'inline-flex';
      drawerScoreBadge.className = `evidence-score-pill ${matchPct >= 70 ? '' : matchPct >= 50 ? 'score-mid' : 'score-low'}`;
    }
    if (drawerMetaText) {
      drawerMetaText.textContent = citMetaText;
    }

    // 3. Update Citations Selector Bars
    const evidenceCitationsBar = document.getElementById('evidence-citations-bar');
    const evidenceCitationsList = document.getElementById('evidence-citations-list');
    const drawerCitationsBar = document.getElementById('drawer-citations-bar');
    const drawerCitationsList = document.getElementById('drawer-citations-list');

    const renderChipsHtml = () => {
      return activeEvidenceState.allCitations
        .map((item, idx) => {
          const isActive = idx === activeIndex ? 'active' : '';
          return `
            <button class="evidence-nav-chip ${isActive}" onclick="window.renderEvidenceInspector(window.__activeEvidenceList[${idx}], window.__activeEvidenceList, '${RAG.utils.escapeHtml(activeEvidenceState.query).replace(/'/g, "\\'")}', ${idx})">
              <span>[${idx + 1}]</span>
              <span>${RAG.utils.escapeHtml(item.filename)}</span>
              <span>p.${item.page || 1}</span>
            </button>
          `;
        })
        .join('');
    };

    if (activeEvidenceState.allCitations.length > 1) {
      global.__activeEvidenceList = activeEvidenceState.allCitations;
      const chipsHtml = renderChipsHtml();
      if (evidenceCitationsBar && evidenceCitationsList) {
        evidenceCitationsBar.style.display = 'flex';
        evidenceCitationsList.innerHTML = chipsHtml;
      }
      if (drawerCitationsBar && drawerCitationsList) {
        drawerCitationsBar.style.display = 'flex';
        drawerCitationsList.innerHTML = chipsHtml;
      }
    } else {
      if (evidenceCitationsBar) evidenceCitationsBar.style.display = 'none';
      if (drawerCitationsBar) drawerCitationsBar.style.display = 'none';
    }

    // 4. Force Highlights view on mobile/tablet screens to prevent horizontal overflow
    if (window.innerWidth < 1200 && activeEvidenceState.viewMode === 'split') {
      updateEvidenceViewMode('highlights');
    }

    // 5. Route display to Desktop Panel or Mobile Drawer
    if (isDesktop) {
      if (evidencePanel) {
        evidencePanel.classList.remove('workstation-right-collapsed');
        evidencePanel.style.display = 'flex';
      }
    } else {
      openDrawer();
    }

    // Also support fallback citation modal if present and open
    const citationModal = document.getElementById('citation-modal');
    if (citationModal && citationModal.classList.contains('active')) {
      citationModal.classList.add('active');
    }

    fetchAndRenderEvidence(
      activeEvidenceState.docId,
      activeEvidenceState.currentPage,
      activeEvidenceState.chunkId,
      activeEvidenceState.query
    );
  }

  function openEvidenceModal(registryKey, citationIndex) {
    const entry = (global.__citationsRegistry || {})[registryKey];
    if (!entry || !entry.citations || !entry.citations[citationIndex]) {
      return;
    }
    const c = entry.citations[citationIndex];
    renderEvidenceInspector(c, entry.citations, entry.query, citationIndex);
  }

  function showCitationModal(c) {
    renderEvidenceInspector(c, [c], RAG.state?.lastUserQuery || '', 0);
  }

  function initEvidenceListeners() {
    const evidencePrevPageBtn = document.getElementById('evidence-prev-page-btn');
    const evidenceNextPageBtn = document.getElementById('evidence-next-page-btn');
    const drawerPrevPageBtn = document.getElementById('drawer-prev-page-btn');
    const drawerNextPageBtn = document.getElementById('drawer-next-page-btn');

    const drawerCloseBtn = document.getElementById('drawer-close-btn');
    const drawerBackdrop = document.getElementById('evidence-drawer-backdrop');
    const evidenceCollapseBtn = document.getElementById('evidence-collapse-btn');
    const closeCitationBtn = document.getElementById('close-citation-btn');
    const citationModal = document.getElementById('citation-modal');

    // View mode switches - support all split / highlights / document buttons across panel & modal
    document.querySelectorAll('#evidence-tab-split').forEach((btn) => {
      btn.addEventListener('click', () => updateEvidenceViewMode('split'));
    });
    document.querySelectorAll('#evidence-tab-highlights').forEach((btn) => {
      btn.addEventListener('click', () => updateEvidenceViewMode('highlights'));
    });
    document.querySelectorAll('#evidence-tab-document').forEach((btn) => {
      btn.addEventListener('click', () => updateEvidenceViewMode('document'));
    });

    // Pagination handlers
    const handlePrev = () => {
      if (activeEvidenceState.currentPage > 1) {
        activeEvidenceState.currentPage--;
        fetchAndRenderEvidence(
          activeEvidenceState.docId,
          activeEvidenceState.currentPage,
          activeEvidenceState.chunkId,
          activeEvidenceState.query
        );
      }
    };

    const handleNext = () => {
      if (activeEvidenceState.currentPage < activeEvidenceState.totalPages) {
        activeEvidenceState.currentPage++;
        fetchAndRenderEvidence(
          activeEvidenceState.docId,
          activeEvidenceState.currentPage,
          activeEvidenceState.chunkId,
          activeEvidenceState.query
        );
      }
    };

    evidencePrevPageBtn?.addEventListener('click', handlePrev);
    drawerPrevPageBtn?.addEventListener('click', handlePrev);
    evidenceNextPageBtn?.addEventListener('click', handleNext);
    drawerNextPageBtn?.addEventListener('click', handleNext);

    // Close and Collapse triggers
    drawerCloseBtn?.addEventListener('click', closeDrawer);
    drawerBackdrop?.addEventListener('click', closeDrawer);

    evidenceCollapseBtn?.addEventListener('click', () => {
      const panel = document.getElementById('evidence-panel');
      panel?.classList.add('workstation-right-collapsed');
    });

    closeCitationBtn?.addEventListener('click', () => {
      citationModal?.classList.remove('active');
    });

    // Mobile Swipe / Touch Drag handle
    const drawerHandleZone = document.getElementById('drawer-handle-zone');
    if (drawerHandleZone) {
      let startY = 0;
      drawerHandleZone.addEventListener('touchstart', (e) => {
        startY = e.touches[0].clientY;
      }, { passive: true });

      drawerHandleZone.addEventListener('touchmove', (e) => {
        const currentY = e.touches[0].clientY;
        if (currentY - startY > 60) {
          closeDrawer();
        }
      }, { passive: true });

      drawerHandleZone.addEventListener('click', closeDrawer);
    }
  }

  RAG.evidence = {
    fetchAndRenderEvidence,
    renderEvidenceInspector,
    openEvidenceModal,
    showCitationModal,
    updateEvidenceViewMode,
    openDrawer,
    closeDrawer,
    init: initEvidenceListeners,
  };

  global.renderEvidenceInspector = renderEvidenceInspector;
  global.openEvidenceModal = openEvidenceModal;
  global.showCitationModal = showCitationModal;
  global.updateEvidenceViewMode = updateEvidenceViewMode;
})(window);
