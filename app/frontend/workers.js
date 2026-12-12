// Remote index workers: another computer rebuilds an index for this server.
const RemoteWorkerManager = {
    data() {
        return {
            remoteWorkersOpen: false,
            remoteWorkersLoading: false,
            remoteWorkersBusy: false,
            remoteWorkers: [],
            remoteWorkerJobs: [],
            remoteWorkerServerVersion: '',
            remoteWorkerNewName: '',
            remoteWorkerToken: null,
            remoteRebuildIndex: '',
            remoteRebuildWorker: '',
            remoteWorkersTimer: null
        };
    },
    computed: {
        remoteWorkerCommand() {
            if (!this.remoteWorkerToken) return '';
            const server = (window.api && window.api.defaults.baseURL) || window.location.origin;
            const tag = this.remoteWorkerServerVersion || '<same tag as the server>';
            return [
                'docker run -d --name pdfsearch-worker --restart unless-stopped \\',
                '  -v pdfsearch-worker:/data \\',
                `  -e PDFSEARCH_SERVER_URL=${server} \\`,
                `  -e PDFSEARCH_WORKER_TOKEN=${this.remoteWorkerToken.token} \\`,
                `  ghcr.io/ktv02/pdf-searchengine-backend:${tag} \\`,
                '  python remote_worker.py --cache-dir /data/cache'
            ].join('\n');
        },
        remoteRebuildIndices() {
            return this.currentUser.writable_indices && this.currentUser.writable_indices.length
                ? this.currentUser.writable_indices
                : this.indices;
        }
    },
    methods: {
        onRemoteWorkersToggle(event) {
            this.remoteWorkersOpen = event.target.open;
            clearInterval(this.remoteWorkersTimer);
            this.remoteWorkersTimer = null;
            if (this.remoteWorkersOpen) {
                this.fetchRemoteWorkers();
                this.remoteWorkersTimer = setInterval(() => this.fetchRemoteWorkers(true), 10000);
            }
        },
        fetchRemoteWorkers(quiet) {
            if (!quiet) this.remoteWorkersLoading = true;
            return api.get('/admin/remote-workers')
                .then(res => {
                    this.remoteWorkers = res.data.workers || [];
                    this.remoteWorkerJobs = res.data.jobs || [];
                    this.remoteWorkerServerVersion = res.data.server_version || '';
                    if (!this.remoteRebuildIndex) this.remoteRebuildIndex = this.selectedIndex || this.remoteRebuildIndices[0] || '';
                })
                .catch(err => {
                    console.error('Failed to load remote workers:', err);
                    if (!quiet) alert(err.response?.data?.error || 'Failed to load remote workers.');
                })
                .finally(() => { this.remoteWorkersLoading = false; });
        },
        addRemoteWorker() {
            const name = (this.remoteWorkerNewName || '').trim();
            if (!name) return alert('Enter a name for the worker.');
            this.remoteWorkersBusy = true;
            api.post('/admin/remote-workers', { name })
                .then(res => {
                    this.remoteWorkerToken = { name: res.data.worker.name, token: res.data.token };
                    this.remoteWorkerNewName = '';
                    return this.fetchRemoteWorkers(true);
                })
                .catch(err => alert(err.response?.data?.error || 'Failed to add the worker.'))
                .finally(() => { this.remoteWorkersBusy = false; });
        },
        removeRemoteWorker(worker) {
            if (!confirm(`Remove worker "${worker.name}"? Its token stops working.`)) return;
            this.remoteWorkersBusy = true;
            api.delete(`/admin/remote-workers/${encodeURIComponent(worker.id)}`)
                .then(() => this.fetchRemoteWorkers(true))
                .catch(err => alert(err.response?.data?.error || 'Failed to remove the worker.'))
                .finally(() => { this.remoteWorkersBusy = false; });
        },
        startRemoteRebuild() {
            if (!this.remoteRebuildIndex) return alert('Select an index.');
            this.remoteWorkersBusy = true;
            api.post('/admin/remote-workers/jobs', {
                index_name: this.remoteRebuildIndex,
                worker_id: this.remoteRebuildWorker || null
            })
                .then(() => {
                    if (this.startTaskPolling) this.startTaskPolling();
                    return this.fetchRemoteWorkers(true);
                })
                .catch(err => alert(err.response?.data?.error || 'Failed to start the rebuild.'))
                .finally(() => { this.remoteWorkersBusy = false; });
        },
        cancelRemoteJob(job) {
            if (!confirm(`Cancel the rebuild of "${job.index_name}"? The current index stays as it is.`)) return;
            api.post(`/admin/remote-workers/jobs/${encodeURIComponent(job.id)}/cancel`)
                .then(() => this.fetchRemoteWorkers(true))
                .catch(err => alert(err.response?.data?.error || 'Failed to cancel the job.'));
        },
        remoteWorkerName(workerId) {
            const worker = this.remoteWorkers.find(item => item.id === workerId);
            return worker ? worker.name : (workerId ? 'removed worker' : 'any worker');
        },
        describeRemoteWorker(worker) {
            const info = worker.info || {};
            const parts = [];
            if (info.cpu_count) parts.push(`${info.cpu_count} cores`);
            if (info.memory_bytes) parts.push(`${Math.round(info.memory_bytes / 1024 ** 3)} GB RAM`);
            if (info.gpus && info.gpus.length) parts.push(info.gpus.join(', '));
            if (info.platform) parts.push(info.platform);
            if (info.version) parts.push(info.version);
            return parts.join(' · ');
        },
        remoteWorkerLastSeen(worker) {
            if (!worker.last_seen) return 'never connected';
            const seconds = Math.max(0, Math.round(Date.now() / 1000 - worker.last_seen));
            if (seconds < 90) return `seen ${seconds} s ago`;
            if (seconds < 7200) return `seen ${Math.round(seconds / 60)} min ago`;
            return `seen ${new Date(worker.last_seen * 1000).toLocaleString()}`;
        },
        describeRemoteJob(job) {
            const progress = job.progress || {};
            if (['claimed', 'building'].includes(job.state) && progress.total) {
                return `${progress.phase || 'indexing'} ${progress.done || 0}/${progress.total}`;
            }
            return job.state;
        },
        remoteJobActive(job) {
            return ['queued', 'claimed', 'building'].includes(job.state);
        }
    },
    beforeDestroy() {
        clearInterval(this.remoteWorkersTimer);
    }
};
