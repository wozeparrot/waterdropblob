(() => {
  'use strict';

  const COLORS = window.WDBCharts.palette;
  const api = path => `/api/v1${path}`;
  const historyKey = (runId, metric) => JSON.stringify([runId, metric]);

  document.addEventListener('alpine:init', () => {
    Alpine.store('tracker', {
      runs: [],
      selectedIds: [],
      chartRuns: [],
      histories: {},
      historyRevisions: {},
      hiddenMetrics: [],
      chartsPerRow: 4,
      viewportWidth: window.innerWidth,
      fullscreenMetric: null,
      detailRun: null,
      drawerOpen: false,
      drawerTab: 'charts',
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

      async start() {
        if (this._started) return;
        this._started = true;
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
        this.selectedIds = this.selectedIds.filter(id => present.has(id));
        const firstLiveRuns = !hadRuns && this.runs.length > 0;
        if ((!this._selectionInitialized || firstLiveRuns) && !this.selectedIds.length && this.runs.length) {
          this.selectedIds = [this.runs[0].id];
        }
        this._selectionInitialized = true;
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
        this.loadSelectedRuns(false);
      },

      selectAllRuns() {
        this.selectedIds = [...new Set([...this.selectedIds, ...this.filteredRuns().map(run => run.id)])];
        this.loadSelectedRuns(false);
      },

      selectNone() {
        this.selectedIds = [];
        this.loadSelectedRuns(false);
      },

      loadSelectedRuns(background = false) {
        // Live revisions coalesce behind the current request instead of cancelling
        // it forever. A foreground selection change still invalidates stale work.
        if (!background || !this._chartWorker) this._chartSequence += 1;
        this._chartQueued = true;
        if (!background) this.chartLoading = true;
        if (this._chartWorker) return this._chartWorker;
        this._chartWorker = (async () => {
          try {
            while (this._chartQueued) {
              this._chartQueued = false;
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

      async _loadChartData(sequence) {
        if (!this.selectedIds.length) {
          if (sequence === this._chartSequence) {
            this.closeFullscreen();
            this.chartRuns = [];
            this.histories = {};
            this.historyRevisions = {};
          }
          return;
        }
        try {
          const ids = [...this.selectedIds];
          const details = await Promise.all(ids.map(id => this.request(`/run?id=${encodeURIComponent(id)}`)));
          if (sequence !== this._chartSequence) return;
          this.chartRuns = details;
          if (this.fullscreenMetric && !this.metrics().includes(this.fullscreenMetric)) this.closeFullscreen();
          if (this.detailRun) {
            const refreshed = details.find(run => run.id === this.detailRun.id);
            if (refreshed) this.detailRun = refreshed;
          }

          const nextHistories = {};
          const nextRevisions = {};
          const pending = [];
          for (const run of details) {
            for (const metric of run.metrics || []) {
              const key = historyKey(run.id, metric);
              if (this.historyRevisions[key] === run.revision && this.histories[key]) {
                nextHistories[key] = this.histories[key];
                nextRevisions[key] = run.revision;
                continue;
              }
              pending.push((async () => {
                const history = await this.request(`/history?run=${encodeURIComponent(run.id)}&metric=${encodeURIComponent(metric)}&max_points=1000`);
                return { key, revision: run.revision, history };
              })());
            }
          }
          const loaded = await Promise.all(pending);
          if (sequence !== this._chartSequence) return;
          for (const item of loaded) {
            nextHistories[item.key] = item.history;
            nextRevisions[item.key] = item.revision;
          }
          this.histories = nextHistories;
          this.historyRevisions = nextRevisions;
          this.error = '';
        } catch (error) {
          if (sequence === this._chartSequence) this.error = error.message || String(error);
        }
      },

      metrics() {
        return [...new Set(this.chartRuns.flatMap(run => run.metrics || []))].sort((a, b) => a.localeCompare(b));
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
          color: this.seriesColor(this.selectedIds.indexOf(run.id)),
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

      drawChart(element, metric) {
        const series = this.seriesForMetric(metric);
        const signature = series.map(item => `${item.run.id}:${item.color}:${this.historyRevisions[historyKey(item.run.id, metric)] || 0}:${item.points.length}`).join('|');
        if (element._wdbSignature === signature) return;
        element._wdbSignature = signature;
        window.WDBCharts.render(element, series, { label: metric });
      },

      seriesColor(index) { return COLORS[((index % COLORS.length) + COLORS.length) % COLORS.length]; },

      async openRunDetails(id) {
        this.closeFullscreen();
        const sequence = ++this._detailSequence;
        this.drawerOpen = true;
        this.drawerTab = 'run';
        this.detailLoading = true;
        this.detailRun = null;
        try {
          const run = await this.request(`/run?id=${encodeURIComponent(id)}`);
          if (sequence !== this._detailSequence) return;
          this.detailRun = run;
        } catch (error) {
          if (sequence === this._detailSequence) this.announce(error.message || String(error));
        } finally {
          if (sequence === this._detailSequence) this.detailLoading = false;
        }
      },

      openChartSettings() {
        this.closeFullscreen();
        this._detailSequence += 1;
        this.drawerTab = 'charts';
        this.drawerOpen = true;
        this.detailLoading = false;
      },

      closeDrawer() {
        this._detailSequence += 1;
        this.drawerOpen = false;
        this.detailLoading = false;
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
