/**
 * Server-Sent Events (SSE) Stream Reader with Abort Controller support
 */
class SSEClient {
  constructor() {
    this.abortController = null;
  }

  async streamQuery({
    message,
    conversationId,
    roomId,
    projectId,
    documentIds,
    provider,
    model,
    temperature,
    topK,
    onStatus,
    onMeta,
    onToken,
    onCitations,
    onVisualization,
    onDone,
    onError,
  }) {
    if (this.abortController) {
      this.abortController.abort();
    }
    this.abortController = new AbortController();

    const headers = {
      'Content-Type': 'application/json',
      'Accept': 'text/event-stream',
    };
    const token = window.API?.getAccessToken ? window.API.getAccessToken() : null;
    if (token) {
      headers['Authorization'] = `Bearer ${token}`;
    }
    if (window.API?.getOrCreateDeviceId) {
      headers['X-Device-ID'] = window.API.getOrCreateDeviceId();
    }
    if (window.API?.getDeviceFingerprint) {
      headers['X-Device-Fingerprint'] = window.API.getDeviceFingerprint();
    }
    let csrfToken = window.API?.getCsrfToken ? window.API.getCsrfToken() : null;
    if (!csrfToken && window.API?.fetchCsrfToken) {
      csrfToken = await window.API.fetchCsrfToken();
    }
    if (csrfToken) {
      headers['X-CSRF-Token'] = csrfToken;
    }

    let slowNoticeTimer = null;
    let firstTokenAbortTimer = null;
    let receivedContent = false;

    const clearWatchdogs = () => {
      if (slowNoticeTimer) {
        clearTimeout(slowNoticeTimer);
        slowNoticeTimer = null;
      }
      if (firstTokenAbortTimer) {
        clearTimeout(firstTokenAbortTimer);
        firstTokenAbortTimer = null;
      }
    };

    try {
      if (onStatus) {
        slowNoticeTimer = setTimeout(() => {
          if (!receivedContent) {
            onStatus('Local AI model is warming up or processing a dense query—hang tight...');
          }
        }, 6000);
      }
      firstTokenAbortTimer = setTimeout(() => {
        if (!receivedContent && this.abortController) {
          this.abortController.abort();
        }
      }, 60000);

      const response = await fetch('/api/chat/stream', {
        method: 'POST',
        headers,
        body: JSON.stringify({
          message,
          conversation_id: conversationId,
          room_id: roomId || null,
          project_id: projectId || null,
          document_ids: documentIds && documentIds.length > 0 ? documentIds : null,
          provider: provider || null,
          model: model || null,
          temperature: temperature || 0.2,
          top_k: topK || 4,
        }),
        signal: this.abortController.signal,
      });

      if (!response.ok) {
        if (response.status === 401) {
          const authError = new Error('Authentication required to access this conversation.');
          authError.status = 401;
          authError.isAuthRequired = true;
          if (window.showAuthModal) {
            window.showAuthModal('signin', 'Authentication required to access this conversation. Please sign in or register.');
          }
          throw authError;
        }
        const errorText = await response.text();
        throw new Error(`Server returned HTTP ${response.status}: ${errorText}`);
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder('utf-8');
      let buffer = '';

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;
        if (!receivedContent) {
          receivedContent = true;
          clearWatchdogs();
        }

        buffer += decoder.decode(value, { stream: true });
        const events = buffer.split(/\r?\n\r?\n/);
        buffer = events.pop(); // Keep partial frame in buffer

        let tokenBatch = '';
        const flushTokenBatch = () => {
          if (tokenBatch && onToken) {
            const batch = tokenBatch;
            tokenBatch = '';
            onToken(batch);
          } else {
            tokenBatch = '';
          }
        };

        for (const rawEvent of events) {
          if (!rawEvent.trim()) continue;

          let eventType = 'message';
          let eventData = '';

          const lines = rawEvent.split(/\r?\n/);
          for (const line of lines) {
            if (line.startsWith('event:')) {
              eventType = line.slice(6).trim();
            } else if (line.startsWith('data:')) {
              eventData = line.slice(5).trim();
            }
          }

          if (!eventData) continue;

          try {
            const parsed = JSON.parse(eventData);

            if (eventType === 'token') {
              if (onToken && parsed.token) {
                tokenBatch += parsed.token;
              }
              continue;
            }

            flushTokenBatch();

            if (eventType === 'status' && onStatus) {
              onStatus(parsed.message || parsed);
            } else if (eventType === 'meta' && onMeta) {
              onMeta(parsed);
            } else if (eventType === 'citations' && onCitations) {
              onCitations(parsed.citations || []);
            } else if (eventType === 'visualization' && onVisualization) {
              onVisualization(parsed);
            } else if (eventType === 'done' && onDone) {
              onDone(parsed);
            } else if (eventType === 'error' && onError) {
              onError(parsed.message || 'Stream error occurred.');
            }
          } catch (e) {
            console.error('Failed to parse SSE JSON payload:', eventData, e);
          }
        }
        flushTokenBatch();
      }
    } catch (err) {
      if (err.name === 'AbortError') {
        console.log('RAG streaming request was aborted by client.');
        if (!receivedContent && onError) {
          onError('The AI server took too long to respond. Please try again.');
        }
      } else {
        console.error('SSE streaming error:', err);
        if (onError) onError(err.message || 'Connection lost.');
      }
    } finally {
      clearWatchdogs();
      this.abortController = null;
    }
  }

  abort() {
    if (this.abortController) {
      this.abortController.abort();
      this.abortController = null;
    }
  }
}

window.SSEClient = SSEClient;
