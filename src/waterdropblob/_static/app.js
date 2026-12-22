(() => {
  'use strict';

  const COLORS = window.WDBCharts.palette;
  const api = path => `/api/v1${path}`;

  document.addEventListener('alpine:init', () => {
    Alpine.store('tracker', {
      runs: [],
      activeRun: null,
      selectedId: null,
      selectedMetrics: [],
      histories: {},
      mode: 'run',
      compareIds: [],
      compareRuns: [],
      compareMetric: '',
      compareHistories: {},
      compareLoading: false,
      query: '',
      projectFilter: '*',
      groupFilter: '*',
      statusFilter: '*',
      revision: 0,
      database: '',
      loading: true,
      detailLoading: false,
      refreshing: false,
      connected: false,
      offline: !navigator.onLine,
      error: '',
      notice: '',
      now: Date.now() / 1000,
      _started: false,
      _events: null,
      _snapshotSequence: 0,
      _detailSequence: 0,
      _compareSequence: 0,
      _noticeSequence: 0,

      get activeSummary() {
        return this.runs.find(run => run.id === this.selectedId) || null;
      },

      async request(path) {
        const response = await fetch(api(path), { headers: { Accept: 'application/json' }, cache: 'no-store' });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
        return data;
      },

      async start() {
        if (this._started) return;
        this._started = true;
        window.addEventListener('online', () => { this.offline = false; this.refresh(); });
        window.addEventListener('offline', () => { this.offline = true; this.connected = false; });
        window.addEventListener('beforeunload', () => this._events?.close());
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
        try {
          await this.refreshSnapshot(false);
        } finally {
          this.refreshing = false;
        }
      },

      async refreshSnapshot(background = false) {
        const sequence = ++this._snapshotSequence;
        if (!background && !this.runs.length) this.loading = true;
        try {
          const snapshot = await this.request('/snapshot');
          if (sequence !== this._snapshotSequence) return;
          this.revision = Number(snapshot.revision || 0);
          this.database = snapshot.database || '';
          this.runs = Array.isArray(snapshot.runs) ? snapshot.runs : [];
          this.error = '';
          this.compareIds = this.compareIds.filter(id => this.runs.some(run => run.id === id));
          if (!this.selectedId || !this.runs.some(run => run.id === this.selectedId)) {
            this.selectedId = this.runs[0]?.id || null;
            this.activeRun = null;
          }
          if (this.mode === 'compare') {
            if (this.compareIds.length >= 2) await this.loadComparison(background);
          } else if (this.selectedId) {
            await this.loadRun(this.selectedId, background);
          }
        } catch (error) {
          if (sequence === this._snapshotSequence) this.error = error.message || String(error);
        } finally {
          if (sequence === this._snapshotSequence) this.loading = false;
        }
      },

      applyLiveRuns(data) {
        if (!data || !Array.isArray(data.runs)) return;
        this.revision = Number(data.revision || this.revision);
        this.runs = data.runs;
        this.error = '';
        this.compareIds = this.compareIds.filter(id => this.runs.some(run => run.id === id));
        if (!this.selectedId || !this.runs.some(run => run.id === this.selectedId)) {
          this.selectedId = this.runs[0]?.id || null;
          this.activeRun = null;
        }
        if (this.mode === 'compare') {
          if (this.compareIds.length >= 2) this.loadComparison(true);
        } else if (this.selectedId) {
          this.loadRun(this.selectedId, true);
        }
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

      async selectRun(id) {
        if (!id) return;
        this.mode = 'run';
        await this.loadRun(id, false);
      },

      async showRun() {
        this.mode = 'run';
        const id = this.selectedId || this.runs[0]?.id;
        if (id && (!this.activeRun || this.activeRun.id !== id)) await this.loadRun(id, false);
      },

      async loadRun(id, background = false) {
        const sequence = ++this._detailSequence;
        const hadRun = this.activeRun?.id === id;
        const changed = this.selectedId !== id || !this.activeRun;
        this.selectedId = id;
        this.mode = 'run';
        if (!background) this.detailLoading = true;
        if (changed && !background) {
          this.activeRun = null;
          this.histories = {};
          this.selectedMetrics = [];
        }
        try {
          const run = await this.request(`/run?id=${encodeURIComponent(id)}`);
          if (sequence !== this._detailSequence || this.selectedId !== id) return;
          const previousMetrics = this.selectedMetrics.filter(metric => run.metrics.includes(metric));
          this.activeRun = run;
          this.selectedMetrics = hadRun ? previousMetrics : run.metrics.slice(0, 6);
          this.error = '';
          await Promise.all(this.selectedMetrics.map(metric => this.loadHistory(metric, id, sequence)));
        } catch (error) {
          if (sequence === this._detailSequence) this.error = error.message || String(error);
        } finally {
          if (sequence === this._detailSequence) this.detailLoading = false;
        }
      },

      async loadHistory(metric, runId = this.selectedId, detailSequence = this._detailSequence) {
        if (!runId || !metric) return;
        try {
          const history = await this.request(`/history?run=${encodeURIComponent(runId)}&metric=${encodeURIComponent(metric)}&max_points=1000`);
          if (runId === this.selectedId && detailSequence === this._detailSequence) this.histories[metric] = history;
        } catch (error) {
          if (detailSequence === this._detailSequence) this.error = error.message || String(error);
        }
      },

      toggleMetric(metric) {
        if (this.selectedMetrics.includes(metric)) {
          this.selectedMetrics = this.selectedMetrics.filter(value => value !== metric);
          return;
        }
        this.selectedMetrics = [...this.selectedMetrics, metric];
        this.loadHistory(metric);
      },

      drawMetric(element, metric) {
        const history = this.histories[metric];
        if (!history || !this.activeRun) return;
        const signature = `${this.activeRun.id}:${this.activeRun.revision}:${metric}:${history.total}:${history.points.length}`;
        if (element._wdbSignature === signature && element._wdbHistory === history) return;
        element._wdbSignature = signature;
        element._wdbHistory = history;
        window.WDBCharts.render(element, [{ id: this.activeRun.id, label: metric, color: COLORS[0], points: history.points }], {
          label: `${this.activeRun.name} / ${metric}`,
          height: 245,
        });
      },

      canAddCompare() { return this.compareIds.length < 8; },

      toggleCompare(id) {
        if (!id) return;
        if (this.compareIds.includes(id)) {
          this.compareIds = this.compareIds.filter(value => value !== id);
          this.compareRuns = this.compareRuns.filter(run => run.id !== id);
        } else {
          if (!this.canAddCompare()) {
            this.announce('Comparisons are limited to 8 runs. Remove a run first.');
            return;
          }
          this.compareIds = [...this.compareIds, id];
        }
        if (this.mode === 'compare') {
          if (this.compareIds.length >= 2) this.loadComparison(false);
          else this.compareLoading = false;
        }
      },

      clearCompare() {
        this._compareSequence += 1;
        this.compareIds = [];
        this.compareRuns = [];
        this.compareHistories = {};
        this.compareMetric = '';
        this.compareLoading = false;
      },

      compareGroup() {
        const runs = this.filteredRuns();
        if (runs.length < 2) {
          this.announce('The current filters contain fewer than two runs.');
          return;
        }
        if (runs.length > 8) this.announce(`Comparing the 8 most recently updated of ${runs.length} filtered runs.`);
        this.compareIds = runs.slice(0, 8).map(run => run.id);
        this.showCompare();
      },

      async showCompare() {
        this.mode = 'compare';
        if (this.compareIds.length < 2) {
          this.announce('Select at least two runs using the check marks in the sidebar.');
          return;
        }
        await this.loadComparison(false);
      },

      commonMetrics() {
        if (!this.compareRuns.length) return [];
        return this.compareRuns.reduce((common, run) => common.filter(metric => (run.metrics || []).includes(metric)), [...(this.compareRuns[0].metrics || [])]);
      },

      async loadComparison(background = false) {
        if (this.compareIds.length < 2) return;
        const sequence = ++this._compareSequence;
        if (!background) this.compareLoading = true;
        try {
          const details = await Promise.all(this.compareIds.map(id => this.request(`/run?id=${encodeURIComponent(id)}`)));
          if (sequence !== this._compareSequence) return;
          this.compareRuns = details;
          const common = this.commonMetrics();
          if (!common.includes(this.compareMetric)) this.compareMetric = common[0] || '';
          if (!this.compareMetric) {
            this.compareHistories = {};
            return;
          }
          const metric = this.compareMetric;
          const histories = await Promise.all(details.map(run => this.request(`/history?run=${encodeURIComponent(run.id)}&metric=${encodeURIComponent(metric)}&max_points=1000`)));
          if (sequence !== this._compareSequence || metric !== this.compareMetric) return;
          this.compareHistories = Object.fromEntries(details.map((run, index) => [run.id, histories[index]]));
          this.error = '';
        } catch (error) {
          if (sequence === this._compareSequence) this.error = error.message || String(error);
        } finally {
          if (sequence === this._compareSequence) this.compareLoading = false;
        }
      },

      drawComparison(element) {
        if (!this.compareMetric || !this.compareRuns.length) return;
        const histories = this.compareHistories;
        if (!this.compareRuns.every(run => histories[run.id]?.metric === this.compareMetric)) return;
        const signature = `${this.compareMetric}:` + this.compareRuns.map(run => `${run.id}:${run.revision}:${histories[run.id]?.points?.length || 0}`).join(':');
        if (element._wdbSignature === signature && element._wdbHistories === histories) return;
        element._wdbSignature = signature;
        element._wdbHistories = histories;
        const series = this.compareRuns.map((run, index) => ({
          id: run.id,
          label: run.name,
          color: this.seriesColor(index),
          points: histories[run.id]?.points || [],
        }));
        window.WDBCharts.render(element, series, { label: `Comparison of ${this.compareMetric}`, height: 390 });
      },

      seriesColor(index) { return COLORS[index % COLORS.length]; },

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
