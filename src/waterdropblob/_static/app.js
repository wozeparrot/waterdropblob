(() => {
  'use strict';

  const COLORS = window.WDBCharts.palette;
  const api = path => `/api/v1${path}`;
  const historyKey = (runId, metric) => JSON.stringify([runId, metric]);
  const PREFERENCES_KEY = 'waterdropblob.charts.v1';
  const BACKGROUND_REFRESH_MS = 1000;
  const NEW_RUN_METRIC_CHUNK = 12;

  document.addEventListener('alpine:init', () => {
    Alpine.store('tracker', {
      runs: [],
      selectedIds: [],
      chartRuns: [],
      runDetailsCache: {},
      histories: {},
      historyRevisions: {},
      hiddenMetrics: [],
      metricOrder: [],
      draggedMetric: null,
      dropTargetMetric: null,
      dropTargetEnd: false,
      chartsPerRow: 4,
      viewportWidth: window.innerWidth,
      fullscreenMetric: null,
      sharedZoom: null,
      runDetailsOpen: false,
      detailRun: null,
      drawerOpen: false,
      chartLoading: false,
      detailLoading: false,
      query: '',
      projectFilter: '*',
      groupFilter: '*',
      statusFilter: '*',
      revision: 0,
      database: '',
      loading: true,
      refreshing: false,
      connected: false,
      offline: !navigator.onLine,
      error: '',
      notice: '',
      now: Date.now() / 1000,
      _started: false,
      _events: null,
      _snapshotSequence: 0,
      _chartSequence: 0,
      _chartWorker: null,
      _chartQueued: false,
      _chartUrgent: false,
      _chartThrottleCancel: null,
      _lastChartLoadAt: 0,
      _detailSequence: 0,
      _noticeSequence: 0,
      _selectionInitialized: false,

      async request(path) {
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 20_000);
        try {
          const response = await fetch(api(path), { headers: { Accept: 'application/json' }, cache: 'no-store', signal: controller.signal });
          const data = await response.json().catch(() => ({}));
          if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
          return data;
        } catch (error) {
          if (error.name === 'AbortError') throw new Error('Chart data request timed out after 20 seconds');
          throw error;
        } finally {
          window.clearTimeout(timeout);
        }
      },

      restorePreferences() {
        try {
          const saved = JSON.parse(localStorage.getItem(PREFERENCES_KEY) || 'null');
          if (!saved || typeof saved !== 'object') return;
          if (Array.isArray(saved.selectedIds)) {
            this.selectedIds = [...new Set(saved.selectedIds.filter(value => typeof value === 'string'))];
            this._selectionInitialized = true;
          }
          if (Array.isArray(saved.hiddenMetrics)) this.hiddenMetrics = saved.hiddenMetrics.filter(value => typeof value === 'string');
          if (Array.isArray(saved.metricOrder)) this.metricOrder = saved.metricOrder.filter(value => typeof value === 'string');
          if (Number.isInteger(saved.chartsPerRow)) this.chartsPerRow = Math.max(1, Math.min(8, saved.chartsPerRow));
        } catch { /* Local storage can be unavailable or contain old/corrupt data. */ }
      },

      savePreferences() {
        try {
          localStorage.setItem(PREFERENCES_KEY, JSON.stringify({
            selectedIds: [...this.selectedIds],
            hiddenMetrics: [...this.hiddenMetrics],
            chartsPerRow: Number(this.chartsPerRow),
            metricOrder: [...this.metricOrder],
          }));
        } catch { /* Preferences are optional; tracking must continue without them. */ }
      },

      async start() {
        if (this._started) return;
        this._started = true;
        this.restorePreferences();
        Alpine.effect(() => this.savePreferences());
        window.addEventListener('online', () => { this.offline = false; this.refresh(); });
        window.addEventListener('offline', () => { this.offline = true; this.connected = false; });
        window.addEventListener('beforeunload', () => this._events?.close());
        window.addEventListener('resize', () => { this.viewportWidth = window.innerWidth; });
        window.setInterval(() => { this.now = Date.now() / 1000; }, 15_000);
        window.setInterval(() => {
          if (!this.connected && !this.offline && !this.refreshing) this.refreshSnapshot(true);
        }, 5_000);
        await this.refresh();
        this.connectEvents();
      },

      async refresh() {
        if (this.refreshing) return;
        this.refreshing = true;
        try { await this.refreshSnapshot(false); }
        finally { this.refreshing = false; }
      },

      reconcileSelection(hadRuns) {
        const present = new Set(this.runs.map(run => run.id));
        for (const id of Object.keys(this.runDetailsCache)) {
          if (!present.has(id)) delete this.runDetailsCache[id];
        }
        for (const key of Object.keys(this.histories)) {
          if (!present.has(JSON.parse(key)[0])) {
            delete this.histories[key];
            delete this.historyRevisions[key];
          }
        }
        this.selectedIds = this.selectedIds.filter(id => present.has(id));
        const firstLiveRuns = !hadRuns && this.runs.length > 0 && !this._selectionInitialized;
        if ((!this._selectionInitialized || firstLiveRuns) && !this.selectedIds.length && this.runs.length) {
          this.selectedIds = [this.runs[0].id];
        }
        this._selectionInitialized = true;
        this.pruneSelectionCharts();
      },

      async refreshSnapshot(background = false) {
        const sequence = ++this._snapshotSequence;
        if (!background && !this.runs.length) this.loading = true;
        try {
          const snapshot = await this.request('/snapshot');
          if (sequence !== this._snapshotSequence) return;
          const hadRuns = this.runs.length > 0;
          this.revision = Number(snapshot.revision || 0);
          this.database = snapshot.database || '';
          this.runs = Array.isArray(snapshot.runs) ? snapshot.runs : [];
          this.reconcileSelection(hadRuns);
          this.error = '';
          this.loadSelectedRuns(background);
        } catch (error) {
          if (sequence === this._snapshotSequence) this.error = error.message || String(error);
        } finally {
          if (sequence === this._snapshotSequence) this.loading = false;
        }
      },

      applyLiveRuns(data) {
        if (!data || !Array.isArray(data.runs)) return;
        const hadRuns = this.runs.length > 0;
        this.revision = Number(data.revision || this.revision);
        this.runs = data.runs;
        this.reconcileSelection(hadRuns);
        this.error = '';
        this.loadSelectedRuns(true);
      },

      connectEvents() {
        this._events?.close();
        if (typeof EventSource === 'undefined') return;
        const events = new EventSource(api(`/events?after=${encodeURIComponent(this.revision)}`));
        this._events = events;
        events.onopen = () => { this.connected = true; this.offline = false; };
        events.onerror = () => { this.connected = false; };
        events.addEventListener('runs', event => {
          try { this.applyLiveRuns(JSON.parse(event.data)); }
          catch { this.refreshSnapshot(true); }
        });
        events.addEventListener('reset', () => this.refreshSnapshot(true));
      },

      isSelected(id) { return this.selectedIds.includes(id); },

      toggleRun(id) {
        this.selectedIds = this.isSelected(id)
          ? this.selectedIds.filter(value => value !== id)
          : [...this.selectedIds, id];
        this.refreshChartSelection();
      },

      selectAllRuns() {
        this.selectedIds = [...new Set([...this.selectedIds, ...this.filteredRuns().map(run => run.id)])];
        this.refreshChartSelection();
      },

      selectNone() {
        this.selectedIds = [];
        this.refreshChartSelection();
      },

      missingChartData(id) {
        const run = this.runDetailsCache[id];
        if (!run) return true;
        return (run.metrics || []).some(metric => {
          const key = historyKey(id, metric);
          return !this.histories[key] || this.historyRevisions[key] !== run.revision;
        });
      },

      pruneSelectionCharts() {
        this.chartRuns = this.selectedIds.map(id => this.runDetailsCache[id]).filter(Boolean);
        if (!this.selectedIds.length) this.closeFullscreen();
        else if (this.fullscreenMetric && !this.metrics().includes(this.fullscreenMetric)) this.closeFullscreen();
        return this.selectedIds.filter(id => this.missingChartData(id));
      },

      refreshChartSelection() {
        const missing = this.pruneSelectionCharts();
        if (!missing.length) {
          // Cached selection changes need no request. Invalidate any older
          // response so it cannot put a removed series back when it arrives.
          this._chartSequence += 1;
          this._chartQueued = false;
          this.chartLoading = false;
          return;
        }
        this.loadNewRuns(missing);
      },

      async loadNewRuns(ids) {
        const sequence = ++this._chartSequence;
        this._chartQueued = false;
        this.chartLoading = false;
        try {
          await Promise.all(ids.map(id => this.loadNewRun(id, sequence)));
          if (sequence === this._chartSequence) this.error = '';
        } catch (error) {
          if (sequence === this._chartSequence) this.error = error.message || String(error);
        }
      },

      async loadNewRun(id, sequence) {
        let detail = this.runDetailsCache[id];
        if (!detail) {
          detail = await this.request(`/run?id=${encodeURIComponent(id)}`);
          if (sequence !== this._chartSequence) return;
          this.runDetailsCache[id] = detail;
          this.pruneSelectionCharts();
        }
        const chunks = [];
        for (let start = 0; start < detail.metrics.length; start += NEW_RUN_METRIC_CHUNK) {
          chunks.push(detail.metrics.slice(start, start + NEW_RUN_METRIC_CHUNK));
        }
        await Promise.all(chunks.map(async metrics => {
          const selected = metrics.map(metric => `metric=${encodeURIComponent(metric)}`).join('&');
          const payload = await this.request(`/charts?runs=${encodeURIComponent(id)}&known=%7B%7D&max_points=1000&${selected}`);
          if (sequence !== this._chartSequence) return;
          this.mergeChartPayload(payload, true);
        }));
      },

      mergeChartPayload(payload, partial = false) {
        const details = payload.runs || [];
        const histories = { ...this.histories };
        const revisions = { ...this.historyRevisions };
        for (const run of details) {
          this.runDetailsCache[run.id] = run;
          const returned = payload.histories?.[run.id] || {};
          const metrics = partial ? Object.keys(returned) : (run.metrics || []);
          for (const metric of metrics) {
            const key = historyKey(run.id, metric);
            const history = returned[metric];
            if (history) {
              histories[key] = history;
              revisions[key] = run.revision;
            } else if (!histories[key] || revisions[key] !== run.revision) {
              throw new Error(`Server omitted history for ${run.name} / ${metric}`);
            }
          }
        }
        this.histories = histories;
        this.historyRevisions = revisions;
        this.pruneSelectionCharts();
        if (this.detailRun) {
          const refreshed = details.find(run => run.id === this.detailRun.id);
          if (refreshed) this.detailRun = refreshed;
        }
      },

      loadSelectedRuns(background = false, showLoading = true) {

        // Live revisions coalesce behind the current request instead of cancelling
        // it forever. A foreground selection change still invalidates stale work.
        if (!background || !this._chartWorker) this._chartSequence += 1;
        this._chartQueued = true;
        if (!background) {
          if (showLoading) this.chartLoading = true;
          this._chartUrgent = true;
          this._chartThrottleCancel?.();
        }
        if (this._chartWorker) return this._chartWorker;
        this._chartWorker = (async () => {
          try {
            while (this._chartQueued) {
              this._chartQueued = false;
              if (!this._chartUrgent) {
                const remaining = Math.max(0, BACKGROUND_REFRESH_MS - (performance.now() - this._lastChartLoadAt));
                if (remaining > 0) {
                  await new Promise(resolve => {
                    const timer = window.setTimeout(() => {
                      this._chartThrottleCancel = null;
                      resolve();
                    }, remaining);
                    this._chartThrottleCancel = () => {
                      window.clearTimeout(timer);
                      this._chartThrottleCancel = null;
                      resolve();
                    };
                  });
                }
              }
              this._chartUrgent = false;
              this._lastChartLoadAt = performance.now();
              const sequence = this._chartSequence;
              try {
                await this._loadChartData(sequence);
              } finally {
                if (sequence === this._chartSequence) this.chartLoading = false;
              }
            }
          } finally {
            this._chartWorker = null;
            this.chartLoading = false;
          }
        })();
        return this._chartWorker;
      },

      knownChartRevisions() {
        const known = {};
        for (const run of this.chartRuns) {
          const metrics = run.metrics || [];
          if (metrics.length && metrics.every(metric => {
            const key = historyKey(run.id, metric);
            return this.histories[key] && this.historyRevisions[key] === run.revision;
          })) known[run.id] = run.revision;
        }
        return known;
      },

      async _loadChartData(sequence) {
        if (!this.selectedIds.length) {
          if (sequence === this._chartSequence) {
            this.closeFullscreen();
            this.chartRuns = [];
          }
          return;
        }
        try {
          const ids = [...this.selectedIds];
          const known = encodeURIComponent(JSON.stringify(this.knownChartRevisions()));
          const payload = await this.request(`/charts?runs=${encodeURIComponent(ids.join(','))}&known=${known}&max_points=1000`);
          if (sequence !== this._chartSequence) return;
          this.mergeChartPayload(payload);
          this.error = '';
        } catch (error) {
          if (sequence === this._chartSequence) this.error = error.message || String(error);
        }
      },

      metrics() {
        const available = [...new Set(this.chartRuns.flatMap(run => run.metrics || []))];
        const ordered = this.metricOrder.filter(metric => available.includes(metric));
        const included = new Set(ordered);
        const remainder = available.filter(metric => !included.has(metric)).sort((a, b) => a.localeCompare(b));
        return [...ordered, ...remainder];
      },

      startMetricDrag(event, metric) {
        this.draggedMetric = metric;
        this.dropTargetMetric = null;
        this.dropTargetEnd = false;
        event.dataTransfer.effectAllowed = 'move';
        event.dataTransfer.setData('text/plain', metric);
      },

      overMetric(event, target) {
        event.dataTransfer.dropEffect = 'move';
        this.dropTargetMetric = target;
        this.dropTargetEnd = target === null;
      },

      leaveMetric(event) {
        if (event.currentTarget.contains(event.relatedTarget)) return;
        this.dropTargetMetric = null;
        this.dropTargetEnd = false;
      },

      endMetricDrag() {
        this.draggedMetric = null;
        this.dropTargetMetric = null;
        this.dropTargetEnd = false;
      },

      dropMetric(target) {
        const dragged = this.draggedMetric;
        if (!dragged) {
          this.endMetricDrag();
          return;
        }
        const order = this.metrics().filter(metric => metric !== dragged);
        const index = target ? order.indexOf(target) : order.length;
        order.splice(index < 0 ? order.length : index, 0, dragged);
        this.metricOrder = order;
        this.endMetricDrag();
      },

      moveMetricBy(metric, offset) {
        const order = this.metrics();
        const from = order.indexOf(metric);
        const to = from + offset;
        if (from < 0 || to < 0 || to >= order.length) return;
        order.splice(from, 1);
        order.splice(to, 0, metric);
        this.metricOrder = order;
      },

      visibleMetrics() { return this.metrics().filter(metric => !this.hiddenMetrics.includes(metric)); },
      metricHidden(metric) { return this.hiddenMetrics.includes(metric); },

      effectiveChartsPerRow() {
        const requested = Math.max(1, Math.min(8, Number(this.chartsPerRow) || 4));
        if (this.viewportWidth <= 760) return 1;
        const sidebarWidth = this.viewportWidth <= 1050 ? 270 : 300;
        const horizontalPadding = this.viewportWidth <= 1050 ? 24 : 36;
        const availableWidth = Math.max(240, this.viewportWidth - sidebarWidth - horizontalPadding);
        const fittingColumns = Math.max(1, Math.floor((availableWidth + 18) / 258));
        return Math.min(requested, fittingColumns);
      },

      toggleFullscreen(metric) {
        this.fullscreenMetric = this.fullscreenMetric === metric ? null : metric;
      },

      closeFullscreen() { this.fullscreenMetric = null; },

      toggleMetric(metric) {
        this.hiddenMetrics = this.metricHidden(metric)
          ? this.hiddenMetrics.filter(value => value !== metric)
          : [...this.hiddenMetrics, metric];
        if (this.fullscreenMetric === metric && this.metricHidden(metric)) this.closeFullscreen();
      },

      showAllMetrics() { this.hiddenMetrics = []; },
      hideAllMetrics() {
        this.hiddenMetrics = this.metrics();
        this.closeFullscreen();
      },

      seriesForMetric(metric) {
        return this.chartRuns.filter(run => (run.metrics || []).includes(metric)).map(run => ({
          id: run.id,
          label: run.name,
          run,
          color: this.seriesColor(run.id),
          points: this.histories[historyKey(run.id, metric)]?.points || [],
        }));
      },

      historyReady(metric) {
        const series = this.seriesForMetric(metric);
        return series.length > 0 && series.every(item => Boolean(this.histories[historyKey(item.run.id, metric)]));
      },

      totalPoints(metric) {
        return this.seriesForMetric(metric).reduce((total, item) => total + Number(this.histories[historyKey(item.run.id, metric)]?.total || 0), 0);
      },

      isDownsampled(metric) {
        return this.seriesForMetric(metric).some(item => this.histories[historyKey(item.run.id, metric)]?.downsampled);
      },

      setSharedZoom(range) {
        this.sharedZoom = range ? { min: Number(range.min), max: Number(range.max) } : null;
      },

      drawChart(element, metric) {
        const series = this.seriesForMetric(metric);
        const zoom = this.sharedZoom ? `${this.sharedZoom.min}:${this.sharedZoom.max}` : 'full';
        const signature = `${metric}:${zoom}:` + series.map(item => `${item.run.id}:${item.color}:${this.historyRevisions[historyKey(item.run.id, metric)] || 0}:${item.points.length}`).join('|');
        if (element._wdbSignature === signature) return;
        element._wdbSignature = signature;
        window.WDBCharts.render(element, series, { label: metric, zoom: this.sharedZoom, onZoom: range => this.setSharedZoom(range) });
      },

      seriesColor(runId) {
        // FNV-1a gives each UUID a stable palette slot across selections/reloads.
        let hash = 2166136261;
        for (let index = 0; index < runId.length; index += 1) {
          hash ^= runId.charCodeAt(index);
          hash = Math.imul(hash, 16777619);
        }
        return COLORS[(hash >>> 0) % COLORS.length];
      },

      async openRunDetails(id) {
        this.closeFullscreen();
        this.closeDrawer();
        const sequence = ++this._detailSequence;
        this.runDetailsOpen = true;
        this.detailLoading = true;
        this.detailRun = null;
        try {
          const run = await this.request(`/run?id=${encodeURIComponent(id)}`);
          if (sequence !== this._detailSequence) return;
          this.detailRun = run;
          this.runDetailsCache[id] = run;
          this.pruneSelectionCharts();
        } catch (error) {
          if (sequence === this._detailSequence) this.announce(error.message || String(error));
        } finally {
          if (sequence === this._detailSequence) this.detailLoading = false;
        }
      },

      closeRunDetails() {
        this._detailSequence += 1;
        this.runDetailsOpen = false;
        this.detailLoading = false;
      },

      openChartSettings() {
        this.closeFullscreen();
        this.closeRunDetails();
        this.drawerOpen = true;
      },

      closeDrawer() {
        this.drawerOpen = false;
        this.endMetricDrag();
      },

      projects() { return [...new Set(this.runs.map(run => run.project))].sort((a, b) => a.localeCompare(b)); },

      groups() {
        return [...new Set(this.runs.filter(run => this.projectFilter === '*' || run.project === this.projectFilter).map(run => run.group).filter(Boolean))].sort((a, b) => a.localeCompare(b));
      },

      projectChanged() {
        if (this.groupFilter !== '*' && this.groupFilter !== '' && !this.groups().includes(this.groupFilter)) this.groupFilter = '*';
      },

      filteredRuns() {
        const query = this.query.trim().toLocaleLowerCase();
        return this.runs.filter(run => {
          if (this.projectFilter !== '*' && run.project !== this.projectFilter) return false;
          if (this.groupFilter !== '*' && (run.group || '') !== this.groupFilter) return false;
          if (this.statusFilter !== '*' && run.status !== this.statusFilter) return false;
          if (!query) return true;
          const haystack = [run.name, run.id, run.project, run.group || 'ungrouped', run.status, ...(run.tags || [])].join(' ').toLocaleLowerCase();
          return haystack.includes(query);
        });
      },

      hasFilters() { return Boolean(this.query) || this.projectFilter !== '*' || this.groupFilter !== '*' || this.statusFilter !== '*'; },
      clearFilters() { this.query = ''; this.projectFilter = '*'; this.groupFilter = '*'; this.statusFilter = '*'; },
      runningCount() { return this.runs.filter(run => run.status === 'running').length; },
      runPath(run) { return `${run.project} / ${run.group || 'ungrouped'}`; },
      formatNumber(value) { return window.WDBCharts.format(value); },
      formatJSON(value) { try { return JSON.stringify(value ?? {}, null, 2); } catch { return String(value); } },
      isoTime(timestamp) { return timestamp ? new Date(timestamp * 1000).toISOString() : ''; },
      fullTime(timestamp) { return timestamp ? new Date(timestamp * 1000).toLocaleString() : '—'; },

      relativeTime(timestamp) {
        if (!timestamp) return 'never';
        const difference = Math.max(0, this.now - timestamp);
        if (difference < 5) return 'now';
        if (difference < 60) return `${Math.floor(difference)}s ago`;
        if (difference < 3600) return `${Math.floor(difference / 60)}m ago`;
        if (difference < 86400) return `${Math.floor(difference / 3600)}h ago`;
        if (difference < 86400 * 30) return `${Math.floor(difference / 86400)}d ago`;
        return new Date(timestamp * 1000).toLocaleDateString();
      },

      duration(run) {
        if (!run?.created_at) return '—';
        const seconds = Math.max(0, Math.floor((run.finished_at || this.now) - run.created_at));
        if (seconds < 60) return `${seconds}s`;
        if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
        if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
        return `${Math.floor(seconds / 86400)}d ${Math.floor((seconds % 86400) / 3600)}h`;
      },

      announce(message) {
        const sequence = ++this._noticeSequence;
        this.notice = message;
        window.setTimeout(() => { if (sequence === this._noticeSequence) this.notice = ''; }, 6000);
      },
    });

    Alpine.data('dashboard', () => ({
      sidebarOpen: false,
      closeOverlays() {
        this.sidebarOpen = false;
        Alpine.store('tracker').closeFullscreen();
        Alpine.store('tracker').closeDrawer();
        Alpine.store('tracker').closeRunDetails();
      },
      searchShortcut(event) {
        const target = event.target;
        if (event.key === '/' && !event.ctrlKey && !event.metaKey && !event.altKey && !['INPUT', 'TEXTAREA', 'SELECT'].includes(target?.tagName)) {
          event.preventDefault();
          this.sidebarOpen = true;
          Alpine.nextTick(() => document.getElementById('run-search')?.focus());
        }
      },
    }));
  });
})();
