/**
 * Ink2Insights — Realtime Camp Sync Manager
 * 
 * Provides live updates for camp-related screening activity and dashboard statistics
 * using Supabase Realtime WebSocket notifications on zero-PHI camp_live_events table.
 * 
 * Invariants:
 * - Zero PHI: Only event_type, camp_id, and sequence_num are transmitted.
 * - Single active subscription per camp/community (no leaks, no duplicates).
 * - Automatic reconnection handling with missed-event reconciliation.
 * - Graceful degradation: completely inert if Supabase is unconfigured (SQLite mode).
 */

class CampRealtimeManager {
  constructor() {
    this.supabaseClient = null;
    this.activeChannel = null;
    this.activeCampId = null;
    this.activeCommunityId = null;
    this.config = null;
    this.callbacks = new Set();
    this.seenEventIds = new Set();
    this.maxSeenEvents = 500;
    this.isConnecting = false;
    this.reconnectTimer = null;
    this.lastEventId = 0;
    
    // Bind window online event for seamless reconnection
    if (typeof window !== 'undefined') {
      window.addEventListener('online', () => this.handleNetworkOnline());
    }
  }

  /**
   * Initialize Supabase client if configured.
   */
  async init(configOverride = null) {
    if (this.supabaseClient) return true;

    try {
      if (configOverride) {
        this.config = configOverride;
      } else {
        const res = await fetch('/api/config/realtime');
        if (res.ok) {
          this.config = await res.json();
        }
      }

      if (!this.config || !this.config.enabled || !this.config.supabase_url || !this.config.supabase_anon_key) {
        return false;
      }

      // Check for global Supabase JS library (loaded via CDN in index.html)
      if (typeof window !== 'undefined' && window.supabase && typeof window.supabase.createClient === 'function') {
        this.supabaseClient = window.supabase.createClient(
          this.config.supabase_url,
          this.config.supabase_anon_key,
          {
            auth: {
              persistSession: false,
              autoRefreshToken: false,
            },
            realtime: {
              params: {
                eventsPerSecond: 10
              }
            }
          }
        );
        window.supabaseClient = this.supabaseClient;
        return true;
      }
    } catch (err) {
      console.warn('[Realtime] Failed to initialize Supabase client:', err);
    }
    return false;
  }

  /**
   * Subscribe to live updates for a specific camp within a community.
   */
  async subscribeToCamp(campId, communityId, onEventCallback = null) {
    if (!campId || !communityId) return;

    if (onEventCallback && typeof onEventCallback === 'function') {
      this.callbacks.add(onEventCallback);
    }

    // Check if already subscribed or subscribing to this exact camp and community
    if (this.activeCampId === campId && this.activeCommunityId === communityId) {
      if (this.activeChannel && this.isSubscribed) return true;
      if (this._subscribingPromise) return this._subscribingPromise;
    }

    // Initialize client if not yet done
    const ready = await this.init();
    if (!ready || !this.supabaseClient) {
      return false;
    }

    // Unsubscribe from any previous channel before establishing new one (Rule 5: No duplicate subscriptions)
    await this.unsubscribe();

    this.activeCampId = campId;
    this.activeCommunityId = communityId;

    // Attach Supabase access token to Realtime connection
    const supabaseToken = (typeof localStorage !== 'undefined')
      ? (localStorage.getItem('auth_token') || localStorage.getItem('supabase_access_token'))
      : null;
    if (supabaseToken && this.supabaseClient.realtime && typeof this.supabaseClient.realtime.setAuth === 'function') {
      try {
        await this.supabaseClient.realtime.setAuth(supabaseToken.trim());
      } catch (authErr) {
        console.debug('[Realtime] setAuth error:', authErr);
      }
    }

    const channelName = `camp_live:${communityId}:${campId}`;
    
    this._subscribingPromise = new Promise((resolve) => {
      try {
        this.activeChannel = this.supabaseClient.channel(channelName, {
          config: {
            broadcast: { self: false }
          }
        });

        // 1. Peer broadcast listener (zero-PHI low latency)
        this.activeChannel.on(
          'broadcast',
          { event: 'camp_update' },
          (msg) => {
            console.log('[Realtime] Raw broadcast message received:', JSON.stringify(msg));
            const data = (msg && msg.payload) ? msg.payload : msg;
            this.handleIncomingEvent(data);
          }
        );

        // 2. Postgres changes listener (zero-PHI table events)
        this.activeChannel.on(
          'postgres_changes',
          {
            event: 'INSERT',
            schema: 'public',
            table: 'camp_live_events',
            filter: `community_id=eq.${communityId}`
          },
          (payload) => {
            this.handleIncomingEvent(payload.new);
          }
        );

        this.activeChannel.subscribe((status, err) => {
          if (status === 'SUBSCRIBED') {
            this.isSubscribed = true;
            this._subscribingPromise = null;
            console.log(`[Realtime] Connected to live updates for camp ${campId} (community ${communityId})`);
            // Reconcile any events missed during connection
            this.reconcileMissedEvents(campId);
            resolve(true);
          } else if (status === 'CHANNEL_ERROR' || status === 'TIMED_OUT') {
            this.isSubscribed = false;
            this._subscribingPromise = null;
            console.warn(`[Realtime] Subscription ${status}:`, err);
            this.scheduleReconnect();
            resolve(false);
          } else if (status === 'CLOSED') {
            this.isSubscribed = false;
            this._subscribingPromise = null;
            console.debug('[Realtime] Channel closed.');
          }
        });
      } catch (subErr) {
        this.isSubscribed = false;
        this._subscribingPromise = null;
        console.warn('[Realtime] Error subscribing to channel:', subErr);
        this.scheduleReconnect();
        resolve(false);
      }
    });
    return this._subscribingPromise;
  }

  /**
   * Handle incoming event with deduplication and validation.
   */
  handleIncomingEvent(event) {
    if (!event || !event.event_id) return;

    // Boundary check: Verify event belongs to active community
    if (this.activeCommunityId && event.community_id && event.community_id !== this.activeCommunityId) {
      return;
    }

    // Deduplication check: Avoid duplicate execution (Rule 5)
    const eventKey = `${event.event_id}_${event.sequence_num || 0}`;
    if (this.seenEventIds.has(eventKey)) {
      return;
    }

    this.seenEventIds.add(eventKey);
    if (this.seenEventIds.size > this.maxSeenEvents) {
      // Evict oldest entries
      const it = this.seenEventIds.values();
      for (let i = 0; i < 50; i++) {
        this.seenEventIds.delete(it.next().value);
      }
    }

    if (!event.is_broadcast && event.event_id > this.lastEventId) {
      this.lastEventId = event.event_id;
    }

    // Dispatch to registered callbacks
    for (const cb of this.callbacks) {
      try {
        cb(event);
      } catch (cbErr) {
        console.error('[Realtime] Callback error:', cbErr);
      }
    }

    // Also trigger global window.app handler if present
    if (typeof window !== 'undefined' && window.app && typeof window.app.onRealtimeCampUpdate === 'function') {
      try {
        window.app.onRealtimeCampUpdate(event);
      } catch (appErr) {
        console.error('[Realtime] window.app handler error:', appErr);
      }
    }
  }

  /**
   * Update the authentication token on the active Realtime client.
   */
  async setAuth(token) {
    if (!token || !this.supabaseClient) return;
    if (this.supabaseClient.realtime && typeof this.supabaseClient.realtime.setAuth === 'function') {
      try {
        await this.supabaseClient.realtime.setAuth(token.trim());
        console.debug('[Realtime] Auth token updated on active Realtime client');
      } catch (authErr) {
        console.debug('[Realtime] setAuth error:', authErr);
      }
    }
  }

  /**
   * Broadcast a camp update notification to all subscribers in this camp channel.
   */
  broadcastCampUpdate(eventType, campId = null, communityId = null) {
    const targetCamp = campId || this.activeCampId;
    const targetComm = communityId || this.activeCommunityId;
    if (!this.activeChannel || !targetCamp || !targetComm) {
      console.warn('[Realtime] Cannot broadcast, channel or target missing:', { hasChan: !!this.activeChannel, targetCamp, targetComm });
      return false;
    }

    try {
      this.activeChannel.send({
        type: 'broadcast',
        event: 'camp_update',
        payload: {
          event_id: `bc_${Date.now()}`,
          is_broadcast: true,
          camp_id: targetCamp,
          community_id: targetComm,
          event_type: eventType,
          sequence_num: Date.now()
        }
      });
      console.log(`[Realtime] Successfully sent broadcast ${eventType} for camp ${targetCamp}`);
      return true;
    } catch (err) {
      console.warn('[Realtime] broadcast send error:', err);
      return false;
    }
  }

  /**
   * Reconcile any missed events from backend REST endpoint.
   */
  async reconcileMissedEvents(campId) {
    if (!campId) return;
    try {
      const token = (typeof localStorage !== 'undefined') ? (localStorage.getItem('auth_token') || '') : '';
      const headers = token ? { 'Authorization': `Bearer ${token.trim()}` } : {};
      const res = await fetch(`/api/camps/${encodeURIComponent(campId)}/live-events?since_id=${this.lastEventId}`, { headers });
      if (res.ok) {
        const data = await res.json();
        if (data && Array.isArray(data.events) && data.events.length > 0) {
          for (const ev of data.events) {
            this.handleIncomingEvent(ev);
          }
        }
      }
    } catch (recErr) {
      console.debug('[Realtime] Missed event reconciliation skipped:', recErr);
    }
  }

  /**
   * Handle network online event for reconnection.
   */
  handleNetworkOnline() {
    console.log('[Realtime] Network online detected. Reconnecting...');
    if (this.activeCampId && this.activeCommunityId) {
      const campId = this.activeCampId;
      const commId = this.activeCommunityId;
      this.activeCampId = null; // force fresh subscribe
      this.subscribeToCamp(campId, commId).then(() => {
        this.reconcileMissedEvents(campId);
      });
      if (typeof window !== 'undefined' && window.app && typeof window.app.onRealtimeCampUpdate === 'function') {
        window.app.onRealtimeCampUpdate({ event_type: 'CAMP_DATA_UPDATED', camp_id: campId, community_id: commId, event_id: Date.now(), silent: true });
      }
    }
  }

  /**
   * Safely schedule a reconnect attempt with backoff.
   */
  scheduleReconnect() {
    if (this.reconnectTimer) clearTimeout(this.reconnectTimer);
    this.reconnectTimer = setTimeout(() => {
      if (this.activeCampId && this.activeCommunityId) {
        console.log('[Realtime] Attempting reconnection...');
        const campId = this.activeCampId;
        const commId = this.activeCommunityId;
        this.activeCampId = null;
        this.subscribeToCamp(campId, commId);
      }
    }, 3000);
  }

  /**
   * Unsubscribe from current active channel cleanly.
   */
  async unsubscribe() {
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }

    if (this.activeChannel && this.supabaseClient) {
      const chan = this.activeChannel;
      this.activeChannel = null;
      this.activeCampId = null;
      this.isSubscribed = false;
      try {
        await this.supabaseClient.removeChannel(chan);
      } catch (err) {
        console.debug('[Realtime] Error removing channel:', err);
      }
    } else {
      this.activeChannel = null;
      this.activeCampId = null;
      this.isSubscribed = false;
    }
  }

  /**
   * Tear down all subscriptions and callbacks.
   */
  async destroy() {
    await this.unsubscribe();
    this.callbacks.clear();
    this.seenEventIds.clear();
    this.activeCommunityId = null;
  }
}

export const realtimeManager = new CampRealtimeManager();
if (typeof window !== 'undefined') {
  window.realtimeManager = realtimeManager;
}
