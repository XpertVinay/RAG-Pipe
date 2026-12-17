/**
 * Interactive RAG Chat, Streaming SSE Controller, Prompts & Copy Actions Module
 */
(function (global) {
  'use strict';

  global.RAG = global.RAG || {};
  const RAG = global.RAG;
  let sseClient = null;

  function appendMessage(role, content) {
    const messagesContainer = document.getElementById('messages-container');
    if (!messagesContainer) return;
    const row = document.createElement('div');
    row.className = `message-row ${role}`;
    row.innerHTML = `
      <div class="message-avatar">${role === 'user' ? '👤' : '⚡'}</div>
      <div class="message-content-wrapper">
        <div class="message-bubble">${RAG.utils.escapeHtml(content)}</div>
      </div>
    `;
    messagesContainer.appendChild(row);
    RAG.utils.scheduleScrollToBottom(true);
  }

  function renderInitialViewHtml(options = {}) {
    const { title, subtitle, authButtonsHtml, attachedDocsHtml, showQuickPrompts = true } = options;
    return `
      <div class="welcome-screen welcome-minimal">
        <div class="welcome-screen-hero">
          <h3 id="welcome-title">${title || 'What can I help with?'}</h3>
          <p class="welcome-lead">${subtitle || 'Ask grounded questions across your documents or manage client projects.'}</p>
          ${authButtonsHtml || ''}
        </div>

        ${attachedDocsHtml || ''}

        ${showQuickPrompts ? `
          <div class="quick-prompts">
            <div class="quick-prompts-tray">
              <button class="quick-prompt-btn" type="button" onclick="window.usePrompt('Summarize the key concepts and points from the uploaded documents.')">
                <span>✨</span>
                <span>Summarize documents</span>
              </button>
              <button class="quick-prompt-btn" type="button" onclick="window.usePrompt('What are the main topics and key references covered in these files?')">
                <span>🔍</span>
                <span>Extract key references</span>
              </button>
              <button class="quick-prompt-btn" type="button" onclick="window.usePrompt('I want to build a custom application project and schedule a consultation call.')">
                <span>🚀</span>
                <span>Start client project</span>
              </button>
            </div>
          </div>
        ` : ''}
      </div>
    `;
  }

  function renderAttachedDocumentsHtml(docs) {
    if (!docs || docs.length === 0) {
      return `
        <div class="welcome-docs-section welcome-docs-empty">
          <span class="welcome-docs-empty-text">No files attached yet.</span>
          <button class="btn btn-outline welcome-upload-inline-btn" type="button" onclick="document.getElementById('file-input')?.click()">
            + Upload files
          </button>
        </div>
      `;
    }

    const visibleDocs = docs.slice(0, 6);
    const chips = visibleDocs.map((doc) => {
      const icon = RAG.utils.iconMap[doc.file_type] || '📄';
      const status = doc.status || 'completed';
      const isPending = status === 'queued' || status === 'processing';
      const statusDot = isPending
        ? '<span class="status-pulse" style="display:inline-block;width:6px;height:6px;border-radius:50%;background:var(--status-queued);"></span>'
        : (status === 'failed' ? '<span style="color:var(--status-failed);">!</span>' : '');

      return `
        <button type="button" class="welcome-doc-chip" id="welcome-doc-${doc.id}"
          onclick="window.usePrompt('Summarize key points and findings from ${RAG.utils.escapeHtml(doc.filename).replace(/'/g, "\\'")}')"
          title="${RAG.utils.escapeHtml(doc.filename)} (${doc.chunk_count || 0} chunks · ${status})">
          <span>${icon}</span>
          ${statusDot}
          <span class="welcome-doc-chip-name">${RAG.utils.escapeHtml(doc.filename)}</span>
        </button>
      `;
    }).join('');

    const extraCount = docs.length > 6 ? `<span class="welcome-docs-more">+${docs.length - 6} more</span>` : '';

    return `
      <div class="welcome-docs-section welcome-docs-compact">
        <div class="welcome-docs-chips-row">
          ${chips}
          ${extraCount}
          <button class="welcome-doc-chip add-file-chip" type="button" onclick="document.getElementById('file-input')?.click()" title="Upload more files">
            + Add file
          </button>
        </div>
      </div>
    `;
  }

  function updateRoomFilesAndRecentDocs() {
    const roomDocs = RAG.state.currentRoom?.documents || [];
    const activeDocs = RAG.state.activeDocuments || [];
    const docsToShow = roomDocs.length > 0 ? roomDocs : activeDocs;

    // Refresh welcome screen attached documents if welcome screen is active
    const welcomeDocsContainer = document.querySelector('.welcome-docs-section');
    if (welcomeDocsContainer) {
      welcomeDocsContainer.outerHTML = renderAttachedDocumentsHtml(docsToShow);
    }
  }

  function showWelcomeScreen() {
    const messagesContainer = document.getElementById('messages-container');
    if (!messagesContainer) return;
    const currentUser = API.getCurrentUser();

    if (!currentUser) {
      const authButtonsHtml = `
        <div class="welcome-auth-actions">
          <button class="btn btn-primary" onclick="window.showAuthModal ? window.showAuthModal('signin') : (window.switchAuthTab?.('signin'), document.getElementById('auth-modal')?.classList.add('active'))">
            Sign In / Register
          </button>
          <button class="btn btn-outline" id="welcome-demo-login-btn" onclick="document.getElementById('demo-login-btn')?.click()">
            Try Demo
          </button>
        </div>
      `;
      messagesContainer.innerHTML = renderInitialViewHtml({
        title: 'RAG Agent',
        subtitle: 'Sign in or try the demo account to query uploaded files with verifiable source citations.',
        authButtonsHtml,
        showQuickPrompts: false,
      });
      return;
    }

    const roomDocs = RAG.state.currentRoom?.documents || [];
    const activeDocs = RAG.state.activeDocuments || [];
    const docsToShow = roomDocs.length > 0 ? roomDocs : activeDocs;
    const fileCount = docsToShow.length;
    const projectLabel = RAG.state.activeProjectName ? ` · ${RAG.utils.escapeHtml(RAG.state.activeProjectName)}` : '';

    messagesContainer.innerHTML = renderInitialViewHtml({
      title: 'What can I help with?',
      subtitle: fileCount > 0
        ? `${fileCount} indexed file${fileCount === 1 ? '' : 's'} ready${projectLabel} · Grounded answers with source citations`
        : `Upload documents or start a conversation${projectLabel}`,
      attachedDocsHtml: renderAttachedDocumentsHtml(docsToShow),
      showQuickPrompts: true,
    });

    updateRoomFilesAndRecentDocs();
  }

  async function startNewChat() {
    RAG.utils.closeMobileSidebar();
    const currentUser = API.getCurrentUser();
    if (!currentUser) {
      if (RAG.auth?.showAuthModal) {
        RAG.auth.showAuthModal('signin', 'Authentication required. Please sign in or register to start a new chat.');
      } else {
        const authModal = document.getElementById('auth-modal');
        if (authModal) authModal.classList.add('active');
      }
      return;
    }

    const messagesContainer = document.getElementById('messages-container');
    try {
      const title = RAG.state.activeProjectName ? `${RAG.state.activeProjectName} Chat` : 'New Chat';
      const conv = await API.createConversation(title, RAG.state.currentRoomId, RAG.state.activeProjectId || null);
      RAG.state.currentConversationId = conv.id;
      localStorage.setItem('rag_active_conv_id', conv.id);
      const convTitle = document.getElementById('conv-title');
      if (convTitle) convTitle.textContent = title;
      if (messagesContainer) messagesContainer.innerHTML = '';
      showWelcomeScreen();
      updateRoomFilesAndRecentDocs();
      RAG.utils.showToast('Started new chat', 'info');
      if (RAG.history?.loadConversations) RAG.history.loadConversations();
    } catch (e) {
      console.error('Failed to create conversation:', e);
      if (e.message && (e.message.includes('401') || e.message.includes('Authentication required'))) {
        if (RAG.auth?.showAuthModal) {
          RAG.auth.showAuthModal('signin', 'Authentication required to start a new chat.');
        }
      }
    }
  }

  async function submitQuery() {
    const chatInput = document.getElementById('chat-input');
    const sendBtn = document.getElementById('send-btn');
    const messagesContainer = document.getElementById('messages-container');
    const charCounter = document.getElementById('chat-char-counter');

    if (!chatInput) return;
    const rawValue = chatInput.value;
    const text = rawValue.trim();

    // JavaScript Input Validation
    if (RAG.validator) {
      const err = RAG.validator.validateChatMessage(rawValue);
      if (err) {
        chatInput.classList.remove('input-shake');
        void chatInput.offsetWidth;
        chatInput.classList.add('is-invalid', 'input-shake');
        setTimeout(() => chatInput.classList.remove('input-shake'), 400);
        RAG.utils.showToast(err, 'warning');
        chatInput.focus();
        return;
      } else {
        chatInput.classList.remove('is-invalid');
      }
    } else if (!text) {
      return;
    }

    const currentUser = API.getCurrentUser();
    if (!currentUser) {
      if (RAG.auth?.showAuthModal) {
        RAG.auth.showAuthModal('signin', 'Authentication required. Please sign in or register to chat.');
      } else {
        const authModal = document.getElementById('auth-modal');
        if (authModal) authModal.classList.add('active');
        RAG.utils.showToast('Authentication required. Please sign in or register to chat.', 'warning');
      }
      return;
    }

    RAG.state.lastUserQuery = text;

    const welcome = messagesContainer?.querySelector('.welcome-screen');
    if (welcome) welcome.remove();

    RAG.utils?.setIsUserScrolledUp?.(false);
    appendMessage('user', text);
    chatInput.value = '';
    chatInput.style.height = 'auto';
    chatInput.classList.remove('is-invalid');
    if (charCounter) charCounter.style.display = 'none';
    if (sendBtn) sendBtn.disabled = true;

    const streamMessageId = 'msg_' + Date.now() + '_' + Math.random().toString(36).slice(2, 7);
    const assistantRow = document.createElement('div');
    assistantRow.className = 'message-row assistant';
    assistantRow.dataset.messageId = streamMessageId;
    assistantRow.innerHTML = `
      <div class="message-avatar">⚡</div>
      <div class="message-content-wrapper">
        <div class="streaming-status">
          <span class="status-pulse"></span>
          <span class="status-text">Analyzing query and scoping room references...</span>
        </div>
        <div class="message-bubble streaming-bubble">
          <div class="bubble-markdown streaming-markdown" data-message-id="${streamMessageId}"></div>
          <span class="streaming-cursor"></span>
        </div>
      </div>
    `;
    messagesContainer.appendChild(assistantRow);
    RAG.utils.scheduleScrollToBottom(true);

    const avatarEl = assistantRow.querySelector('.message-avatar');
    const statusEl = assistantRow.querySelector('.status-text');
    const bubbleMarkdown = assistantRow.querySelector('.bubble-markdown');
    const streamingCursor = assistantRow.querySelector('.streaming-cursor');

    let accumulatedContent = '';
    let currentCitations = [];
    let receivedMeta = {};

    const roomDocIds = RAG.state.currentRoom?.documents?.map((d) => d.id) || null;

    if (!sseClient) sseClient = new SSEClient();

    await sseClient.streamQuery({
      message: text,
      conversationId: RAG.state.currentConversationId,
      roomId: RAG.state.currentRoomId,
      projectId: RAG.state.activeProjectId || null,
      documentIds: roomDocIds,
      provider: RAG.state.activeSettings?.default_chat_provider,
      model: RAG.state.activeSettings?.default_chat_model,
      topK: RAG.state.activeSettings?.retrieval_top_k || 4,
      onStatus: (msg) => {
        if (statusEl) statusEl.textContent = msg;
      },
      onMeta: (meta) => {
        receivedMeta = meta;
        if (meta?.conversation_id) {
          RAG.state.currentConversationId = meta.conversation_id;
          localStorage.setItem('rag_active_conv_id', meta.conversation_id);
        }
        if (meta.response_type === 'grounded') {
          avatarEl.textContent = '🛡️';
          avatarEl.className = 'message-avatar grounded';
        } else if (meta.response_type === 'ungrounded_sensible') {
          avatarEl.textContent = '💡';
          avatarEl.className = 'message-avatar';
        } else if (meta.response_type === 'insufficient_info' || meta.response_type === 'unverified') {
          avatarEl.textContent = '⚠️';
          avatarEl.className = 'message-avatar insufficient_info';
        } else if (meta.response_type === 'greeting') {
          avatarEl.textContent = '✨';
          avatarEl.className = 'message-avatar greeting';
        } else if (meta.response_type === 'queue_pending') {
          avatarEl.textContent = '⏳';
          avatarEl.className = 'message-avatar queue_pending';
        }
      },
      onToken: (tok) => {
        accumulatedContent += tok;
        if (RAG.markdown?.renderStreaming) {
          RAG.markdown.renderStreaming(bubbleMarkdown, accumulatedContent, {
            isStreaming: true,
            citations: currentCitations,
            messageId: streamMessageId,
          });
        } else {
          bubbleMarkdown.textContent = accumulatedContent;
          RAG.utils.scheduleScrollToBottom();
        }
      },
      onCitations: (citations) => {
        currentCitations = citations || [];
      },
      onVisualization: (vis) => {
        receivedMeta.visualization = vis;
      },
      onDone: (data) => {
        if (sendBtn) sendBtn.disabled = false;
        chatInput.focus();

        const finalCitations = (data && data.citations) || currentCitations;
        const finalMeta = Object.assign({}, receivedMeta, data || {});

        const finalConvId = data?.conversation_id || receivedMeta?.conversation_id;
        if (finalConvId) {
          RAG.state.currentConversationId = finalConvId;
          localStorage.setItem('rag_active_conv_id', finalConvId);
        }

        const wasScrolledUp = RAG.utils?.getIsUserScrolledUp?.() || false;
        const prevScrollTop = messagesContainer ? messagesContainer.scrollTop : 0;

        if (streamingCursor) streamingCursor.remove();

        if (RAG.markdown?.finalizeStreaming) {
          RAG.markdown.finalizeStreaming(assistantRow, {
            content: accumulatedContent || data?.answer || '',
            citations: finalCitations,
            meta: finalMeta,
            timestamp: new Date().toISOString(),
          });
        } else {
          assistantRow.remove();
          if (RAG.markdown?.renderAssistantMessage) {
            RAG.markdown.renderAssistantMessage({
              content: accumulatedContent || data?.answer || '',
              citations: finalCitations,
              meta: finalMeta,
              timestamp: new Date().toISOString(),
            });
          }
        }

        // If the user was reading initial/earlier content, preserve their exact scroll position
        if (wasScrolledUp && messagesContainer) {
          messagesContainer.scrollTop = prevScrollTop;
        }

        if (finalMeta.guardrail_alert || finalMeta.guardrail_blocked) {
          RAG.utils.showToast(
            finalMeta.guardrail_alert || '⚠️ Safety Guardrail: Prohibited query blocked. Repeated violations will restrict your access and be reported to authorities.',
            'error',
            10000
          );
        }

        if (finalMeta.pii_breach_alert) {
          RAG.utils.showToast(finalMeta.pii_breach_alert, 'warning', 8000);
        }

        if (RAG.history?.loadConversations) RAG.history.loadConversations();
      },
      onError: (err) => {
        if (sendBtn) sendBtn.disabled = false;
        assistantRow.remove();

        const errMsg = typeof err === 'string' ? err : (err?.message || '');
        const isAuthErr = err?.status === 401 ||
          err?.isAuthRequired ||
          errMsg.includes('401') ||
          errMsg.toLowerCase().includes('authentication required') ||
          errMsg.toLowerCase().includes('not authenticated');

        if (isAuthErr) {
          if (RAG.auth?.showAuthModal) {
            RAG.auth.showAuthModal('signin', 'Authentication required to access this conversation. Please sign in or register.');
          } else {
            const authModal = document.getElementById('auth-modal');
            if (authModal) authModal.classList.add('active');
            RAG.utils.showToast('Authentication required to access this conversation. Please sign in or register.', 'warning');
          }
          return;
        }

        if (RAG.markdown?.renderAssistantMessage) {
          RAG.markdown.renderAssistantMessage({
            content: `An error occurred: ${errMsg || err}`,
            citations: [],
            meta: { response_type: 'error' },
            timestamp: new Date().toISOString(),
          });
        }
      },
    });
  }

  function copyCode(btn, codeId) {
    const container = document.getElementById(codeId);
    if (!container) return;
    const codeEl = container.querySelector('.browser-code-viewport code') || container.querySelector('pre code') || container.querySelector('code');
    if (!codeEl) return;
    let codeText = codeEl.innerText || codeEl.textContent || '';

    // If it's a terminal block, strip the leading '$ ' prompt on commands for clean execution
    if (container.classList.contains('terminal-block-container')) {
      codeText = codeText
        .split('\n')
        .map((line) => line.replace(/^\$\s+/, ''))
        .join('\n');
    }

    navigator.clipboard.writeText(codeText).then(() => {
      const label = btn.querySelector('.copy-label');
      const icon = btn.querySelector('.copy-icon');
      if (label) label.textContent = 'Copied!';
      if (icon) icon.textContent = '✓';
      btn.classList.add('copied');
      setTimeout(() => {
        if (label) label.textContent = 'Copy';
        if (icon) icon.textContent = '📋';
        btn.classList.remove('copied');
      }, 2000);
    });
  }

  function copyAnswer(btn) {
    const wrapper = btn.closest('.message-content-wrapper');
    if (!wrapper) return;
    const markdownEl = wrapper.querySelector('.bubble-markdown');
    if (!markdownEl) return;
    const textToCopy = markdownEl.innerText || markdownEl.textContent;

    navigator.clipboard.writeText(textToCopy).then(() => {
      const origHtml = btn.innerHTML;
      btn.innerHTML = '<span>✓</span> Copied!';
      btn.classList.add('copied');
      RAG.utils.showToast('Answer copied to clipboard', 'success');
      setTimeout(() => {
        btn.innerHTML = origHtml;
        btn.classList.remove('copied');
      }, 2000);
    });
  }

  function usePrompt(text) {
    const chatInput = document.getElementById('chat-input');
    if (chatInput) {
      chatInput.value = text;
      chatInput.focus();
      submitQuery();
    }
  }

  function retryLastQuery() {
    const chatInput = document.getElementById('chat-input');
    if (RAG.state.lastUserQuery && chatInput) {
      chatInput.value = RAG.state.lastUserQuery;
      submitQuery();
    }
  }

  function initChatListeners() {
    RAG.utils?.initScrollManager?.();

    const chatForm = document.getElementById('chat-form');
    const chatInput = document.getElementById('chat-input');
    const newChatBtn = document.getElementById('new-chat-btn');
    const composerAttachBtn = document.getElementById('composer-attach-btn');
    const fileInput = document.getElementById('file-input');

    newChatBtn?.addEventListener('click', startNewChat);

    composerAttachBtn?.addEventListener('click', () => {
      const currentUser = API.getCurrentUser();
      if (!currentUser) {
        if (RAG.auth?.showAuthModal) {
          RAG.auth.showAuthModal('signin', 'Sign in to upload files.');
        } else {
          document.getElementById('auth-modal')?.classList.add('active');
        }
        return;
      }
      fileInput?.click();
    });

    chatForm?.addEventListener('submit', (e) => {
      e.preventDefault();
      submitQuery();
    });

    chatInput?.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) {
        e.preventDefault();
        submitQuery();
      }
    });

    chatInput?.addEventListener('input', () => {
      chatInput.style.height = 'auto';
      chatInput.style.height = Math.min(chatInput.scrollHeight, 140) + 'px';

      const charCounter = document.getElementById('chat-char-counter');
      const sendBtn = document.getElementById('send-btn');
      const len = chatInput.value.length;

      if (charCounter) {
        if (len > 2500) {
          charCounter.style.display = 'inline-block';
          charCounter.textContent = `${len.toLocaleString()} / 4,000`;
          charCounter.className = 'chat-char-counter' + (len > 4000 ? ' danger' : len > 3500 ? ' warning' : '');
        } else {
          charCounter.style.display = 'none';
        }
      }

      if (len > 4000) {
        chatInput.classList.add('is-invalid');
        if (sendBtn) sendBtn.disabled = true;
      } else {
        chatInput.classList.remove('is-invalid');
        if (sendBtn) sendBtn.disabled = false;
      }
    });

    // Wire document queue banner refresh button
    const queueRefreshBtn = document.getElementById('doc-queue-refresh-btn');
    queueRefreshBtn?.addEventListener('click', () => {
      checkDocumentQueueReadiness(true);
    });
  }

  let wasPreviouslyPending = false;

  function onDocumentStatusEvent(event) {
    const queueBanner = document.getElementById('doc-queue-banner');
    const titleText = document.getElementById('doc-queue-title-text');
    const detailText = document.getElementById('doc-queue-status-detail');
    const chatInput = document.getElementById('chat-input');
    if (!queueBanner) return;

    const fname = event.filename || 'Document';

    if (event.status === 'queued' || event.status === 'processing') {
      wasPreviouslyPending = true;
      queueBanner.style.display = 'block';
      queueBanner.classList.remove('ready');
      if (titleText) {
        titleText.textContent = event.status === 'processing'
          ? `⚙️ Indexing "${fname}" in background...`
          : `⏳ "${fname}" queued for processing...`;
      }
      if (detailText) {
        detailText.textContent = 'Worker is parsing text chunks and embedding vectors into the database.';
      }
    } else if (event.status === 'completed') {
      queueBanner.style.display = 'block';
      queueBanner.classList.add('ready');
      if (titleText) {
        titleText.textContent = `✨ "${fname}" is ready for LLM prompts!`;
      }
      if (detailText) {
        detailText.textContent = `Indexed ${event.chunk_count || 0} chunks into persistent vector store.`;
      }
      if (RAG.utils?.showToast) {
        RAG.utils.showToast(`✨ "${fname}" indexed successfully (${event.chunk_count || 0} chunks)!`, 'success');
      }
      if (chatInput) {
        chatInput.focus();
      }
      setTimeout(() => {
        if (queueBanner && queueBanner.classList.contains('ready')) {
          queueBanner.style.display = 'none';
        }
      }, 6000);
    } else if (event.status === 'failed') {
      queueBanner.style.display = 'block';
      queueBanner.classList.remove('ready');
      if (titleText) {
        titleText.textContent = `⚠️ "${fname}" failed indexing`;
      }
      if (detailText) {
        detailText.textContent = event.error_message || 'Indexing failed or worker timed out. Click Reprocess to retry.';
      }
      if (RAG.utils?.showToast) {
        RAG.utils.showToast(`⚠️ Indexing failed for ${fname}: ${event.error_message || 'Error'}`, 'error');
      }
    }

    // Live update document state in memory and refresh UI pills & welcome cards
    if (RAG.state?.activeDocuments && event.document_id) {
      const match = RAG.state.activeDocuments.find((d) => d.id === event.document_id);
      if (match) {
        match.status = event.status;
        if (event.chunk_count !== undefined) match.chunk_count = event.chunk_count;
        if (event.error_message !== undefined) match.error_message = event.error_message;
      }
    }
    if (RAG.state?.currentRoom?.documents && event.document_id) {
      const match = RAG.state.currentRoom.documents.find((d) => d.id === event.document_id);
      if (match) {
        match.status = event.status;
        if (event.chunk_count !== undefined) match.chunk_count = event.chunk_count;
        if (event.error_message !== undefined) match.error_message = event.error_message;
      }
    }
    updateRoomFilesAndRecentDocs();
  }

  async function checkDocumentQueueReadiness(forceToast = false) {
    const queueBanner = document.getElementById('doc-queue-banner');
    const titleText = document.getElementById('doc-queue-title-text');
    const detailText = document.getElementById('doc-queue-status-detail');
    const chatInput = document.getElementById('chat-input');

    const currentUser = API.getCurrentUser ? API.getCurrentUser() : null;
    if (!currentUser) {
      if (queueBanner) queueBanner.style.display = 'none';
      return;
    }

    try {
      const roomDocIds = RAG.state?.currentRoom?.documents?.map((d) => d.id) || null;
      if (typeof API.checkDocumentsReadiness !== 'function') return;

      const res = await API.checkDocumentsReadiness(RAG.state?.currentRoomId, roomDocIds);
      if (!queueBanner) return;

      if (res && res.pending_count > 0) {
        wasPreviouslyPending = true;
        queueBanner.style.display = 'block';
        queueBanner.classList.remove('ready');
        if (titleText) {
          titleText.textContent = `${res.pending_count} file(s) processing in worker queue...`;
        }
        if (detailText) {
          detailText.textContent = `Worker is parsing & indexing chunks (${res.ready_count}/${res.total} ready). Real-time updates active via SSE.`;
        }
        if (forceToast && RAG.utils?.showToast) {
          RAG.utils.showToast(`${res.pending_count} document(s) currently being indexed by background worker.`, 'info');
        }
      } else if (res && res.total > 0 && res.all_ready && wasPreviouslyPending) {
        wasPreviouslyPending = false;
        queueBanner.style.display = 'block';
        queueBanner.classList.add('ready');
        if (titleText) {
          titleText.textContent = `✨ All ${res.total} document(s) are ready for LLM prompts!`;
        }
        if (detailText) {
          detailText.textContent = 'Document chunks & vectors are persistent in vector store. You can now prompt the LLM.';
        }
        if (RAG.utils?.showToast) {
          RAG.utils.showToast(`✨ Documents ready! You can now ask questions about your documents.`, 'success');
        }
        if (chatInput) {
          chatInput.focus();
        }
        setTimeout(() => {
          if (!wasPreviouslyPending && queueBanner) {
            queueBanner.style.display = 'none';
          }
        }, 6000);
      } else if (res && res.failed_count > 0 && wasPreviouslyPending) {
        wasPreviouslyPending = false;
        queueBanner.style.display = 'block';
        queueBanner.classList.remove('ready');
        if (titleText) {
          titleText.textContent = `⚠️ ${res.failed_count} document(s) failed indexing`;
        }
        if (detailText) {
          detailText.textContent = 'Some documents encountered processing errors. Please check Document Manager to reprocess.';
        }
        if (RAG.utils?.showToast) {
          RAG.utils.showToast(`${res.failed_count} document(s) failed indexing.`, 'error');
        }
      } else {
        queueBanner.style.display = 'none';
        wasPreviouslyPending = false;
      }
    } catch (err) {
      console.warn('Error checking document readiness:', err);
    }
  }

  RAG.chat = {
    appendMessage,
    showWelcomeScreen,
    startNewChat,
    submitQuery,
    copyCode,
    copyAnswer,
    usePrompt,
    retryLastQuery,
    checkDocumentQueueReadiness,
    onDocumentStatusEvent,
    updateRoomFilesAndRecentDocs,
    init: initChatListeners,
  };

  global.appendMessage = appendMessage;
  global.showWelcomeScreen = showWelcomeScreen;
  global.startNewChat = startNewChat;
  global.submitQuery = submitQuery;
  global.copyCode = copyCode;
  global.copyAnswer = copyAnswer;
  global.usePrompt = usePrompt;
  global.retryLastQuery = retryLastQuery;
  global.checkDocumentQueueReadiness = checkDocumentQueueReadiness;
})(window);
