const AI_REQUEST_OPTIONS = { timeout: 10000 };
const AI_STATUS_INTERVAL = 5000;
const AI_START_POLL_INTERVAL = 1000;
// Allow the server's maximum startup time (600 s) plus one request timeout.
const AI_START_TIMEOUT = 600000 + AI_REQUEST_OPTIONS.timeout;
const AI_START_STATES = ['idle', 'checking', 'activating'];
const AI_SESSION_STATES = [...AI_START_STATES, 'ready', 'failed', 'stopped'];

function hasAiFields(data, fields) {
    return data && Object.keys(data).length === fields.length &&
        fields.every(field => Object.prototype.hasOwnProperty.call(data, field));
}

function isAiSlug(value) {
    return typeof value === 'string' && value.length <= 48 && /^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(value);
}

function serializeAiSettings({ enabled, profiles }) {
    return JSON.stringify({
        enabled,
        profiles: profiles.map(({ id, label, provider, indices, idle_seconds, target }) => ({
            id, label, provider, indices, idle_seconds, target
        }))
    });
}

const AIManager = {
    data() {
        return {
            aiProfiles: [],
            aiProfileId: '',
            aiIndices: [],
            aiProfileRequest: 0,
            aiRun: null,
            aiStatusTimer: null,
            aiStartupTimer: null,
            aiNotice: '',
            aiError: '',
            aiSettings: null,
            aiSavedSettings: '',
            aiSettingsRequest: 0,
            aiSettingsBusy: false,
            aiSettingsDenied: false,
            aiSettingsNotice: '',
            aiSettingsError: '',
            aiTargets: [],
            aiTargetsRequest: 0,
            aiTargetsBusy: false,
            aiTargetsError: '',
            aiNextProfileKey: 0
        };
    },
    computed: {
        aiIdentity() {
            return this.currentUser.type && this.currentUser.id
                ? JSON.stringify([this.currentUser.type, this.currentUser.id])
                : '';
        },
        aiSelectedProfile() {
            return this.aiProfiles.find(profile => profile.id === this.aiProfileId);
        },
        aiCanStart() {
            return Boolean(this.aiIdentity && !this.aiRun && this.aiSelectedProfile &&
                this.aiIndices.length && new Set(this.aiIndices).size === this.aiIndices.length &&
                this.aiIndices.every(index => this.aiSelectedProfile.indices.includes(index) && this.aiReadableIndices.includes(index)));
        },
        aiStatusMessage() {
            if (!this.aiRun) return this.aiNotice || 'No AI session running.';
            const messages = {
                creating: 'Preparing the session…',
                idle: 'Waiting for the readiness check…',
                checking: 'Checking model readiness…',
                activating: 'Activating the configured model target…',
                ready: this.aiRun.provider === 'mock' ? 'Simulation ready.' : 'Model ready.',
                failed: 'Startup failed. Stop this session before trying again.',
                stopping: 'Stopping the session…',
                uncertain: 'Session status unknown.'
            };
            return messages[this.aiRun.state];
        },
        aiStartupElapsed() {
            if (!AI_START_STATES.includes(this.aiRun?.state)) return '';
            const seconds = this.aiRun.elapsedSeconds;
            const minutes = Math.floor(seconds / 60);
            return minutes ? `${minutes}m ${seconds % 60}s` : `${seconds}s`;
        },
        aiStopLabel() {
            const state = this.aiRun?.state;
            if (state === 'stopping') return 'Stopping…';
            if (state === 'uncertain') return 'Retry Stop';
            if (state === 'creating' || AI_START_STATES.includes(state)) return 'Cancel Start';
            return 'Stop Session';
        },
        aiReadableIndices() {
            return this.currentUser.readable_indices || [];
        },
        aiCanManageSettings() {
            return this.currentUser.is_admin && !this.aiSettingsDenied;
        }
    },
    watch: {
        currentUser(user, previousUser) {
            const identityChanged = user.type !== previousUser.type || user.id !== previousUser.id;
            const scopeChanged = JSON.stringify(user.readable_indices) !== JSON.stringify(previousUser.readable_indices);
            if (identityChanged || user.is_admin !== previousUser.is_admin) {
                this.resetAiSettings();
            }
            if (identityChanged) {
                this.applyAiProfiles([]);
                this.aiNotice = '';
                this.aiError = '';
            } else if (this.aiRun && this.aiRun.indices.some(index => !this.aiReadableIndices.includes(index))) {
                this.resetAiRun();
                this.aiError = 'Access to the selected indices has changed.';
            }
            if (identityChanged || scopeChanged) this.fetchAiProfiles();
        },
        activeTab(tab) {
            if (tab === 'ai') this.fetchAiProfiles();
        }
    },
    beforeDestroy() {
        this.aiProfileRequest++;
        this.resetAiRun();
        this.resetAiSettings();
    },
    methods: {
        async fetchAiProfiles() {
            const request = ++this.aiProfileRequest;
            const identity = this.aiIdentity;
            if (!identity) return;
            try {
                const { data } = await api.get('/ai/profiles', AI_REQUEST_OPTIONS);
                if (request !== this.aiProfileRequest || identity !== this.aiIdentity) return;
                this.applyAiProfiles(this.readAiProfiles(data, false));
            } catch (error) {
                if (request !== this.aiProfileRequest || identity !== this.aiIdentity) return;
                if ([401, 403, 404].includes(error.response?.status)) this.applyAiProfiles([]);
                else if (!this.aiError) this.aiError = 'Could not refresh AI profiles. Try again later.';
            }
        },
        applyAiProfiles(profiles) {
            const previous = this.aiSelectedProfile;
            this.aiProfiles = profiles;
            if (previous && previous.revision !== this.aiSelectedProfile?.revision) {
                this.aiProfileId = '';
                this.aiIndices = [];
                this.aiError = 'AI profile changed. Select a profile again.';
            }
            const allowed = this.aiSelectedProfile?.indices || [];
            if (this.aiRun && (this.aiSelectedProfile?.provider !== this.aiRun.provider ||
                this.aiRun.indices.some(index => !allowed.includes(index)))) {
                this.resetAiRun();
                this.aiError = 'The selected profile or indices are no longer available.';
            }
            if (!this.aiSelectedProfile) this.aiProfileId = '';
            this.aiIndices = this.aiIndices.filter(index => allowed.includes(index));
            if (!profiles.length) {
                this.aiNotice = '';
                this.aiError = '';
                if (this.activeTab === 'ai') {
                    this.activeTab = 'search';
                    this.$nextTick(() => {
                        if (this.activeTab === 'search') this.$refs.searchTab?.focus();
                    });
                }
            }
        },
        onAiProfileChange() {
            this.aiIndices = [];
            this.aiNotice = '';
            this.aiError = '';
        },
        aiRunIsCurrent(run) {
            return this.aiRun === run && this.aiIdentity === run.identity &&
                run.indices.every(index => this.aiReadableIndices.includes(index));
        },
        clearAiRunTimers() {
            clearTimeout(this.aiStatusTimer);
            clearTimeout(this.aiStartupTimer);
            this.aiStatusTimer = null;
            this.aiStartupTimer = null;
        },
        resetAiRun() {
            this.clearAiRunTimers();
            this.aiRun = null;
        },
        aiSessionPath(run) {
            return '/ai/sessions/' + encodeURIComponent(run.id);
        },
        readAiSession(data, run) {
            if (!hasAiFields(data, ['id', 'profile_id', 'indices', 'state']) ||
                typeof data.id !== 'string' || !/^[A-Za-z0-9_-]+$/.test(data.id) ||
                (run.id && data.id !== run.id) || data.profile_id !== run.profileId ||
                !Array.isArray(data.indices) || data.indices.length !== run.indices.length ||
                data.indices.some((index, position) => index !== run.indices[position]) ||
                !AI_SESSION_STATES.includes(data.state)) throw new Error();
            return data;
        },
        async startAiSession() {
            if (!this.aiCanStart) return;
            const run = {
                id: '',
                identity: this.aiIdentity,
                profileId: this.aiProfileId,
                provider: this.aiSelectedProfile.provider,
                indices: this.aiIndices.slice(),
                state: 'creating',
                startedAt: 0,
                elapsedSeconds: 0
            };
            this.aiRun = run;
            this.aiNotice = '';
            this.aiError = '';
            try {
                const { data } = await api.post('/ai/sessions', {
                    profile_id: run.profileId,
                    ...(run.provider === 'mock' ? {} : { revision: this.aiSelectedProfile.revision }),
                    indices: run.indices
                }, AI_REQUEST_OPTIONS);
                if (!this.aiRunIsCurrent(run)) return;
                const session = this.readAiSession(data, run);
                if (session.state !== 'idle') throw new Error();
                run.id = session.id;
            } catch (error) {
                if (!this.aiRunIsCurrent(run)) return;
                if (run.state === 'stopping') {
                    this.resetAiRun();
                    this.aiNotice = 'Start canceled.';
                } else {
                    this.failAiRun(error, 'Could not create the AI session.');
                }
                return;
            }

            if (run.state === 'stopping') {
                await this.stopAiRun(run);
                return;
            }
            run.state = 'idle';
            run.startedAt = performance.now();
            this.aiStartupTimer = setTimeout(() => {
                if (!this.aiRunIsCurrent(run) || !AI_START_STATES.includes(run.state)) return;
                this.failAiRun(new Error(), 'Timed out waiting for model readiness.');
            }, AI_START_TIMEOUT);
            try {
                const { data } = await api.post(this.aiSessionPath(run) + '/start', null, AI_REQUEST_OPTIONS);
                if (!this.aiRunIsCurrent(run) || !AI_START_STATES.includes(run.state)) return;
                const session = this.readAiSession(data, run);
                // Confirm readiness with the status endpoint.
                if (session.state !== 'ready') this.applyAiSessionState(run, session.state);
            } catch (error) {
                if (this.aiRunIsCurrent(run) && AI_START_STATES.includes(run.state)) {
                    this.failAiRun(error, 'Could not start the AI session.');
                }
                return;
            }
            await this.checkAiStatus(run);
        },
        aiCanPoll(run) {
            return this.aiRunIsCurrent(run) && (AI_START_STATES.includes(run.state) || run.state === 'ready');
        },
        async checkAiStatus(run) {
            if (!this.aiCanPoll(run)) return;
            try {
                const { data } = await api.get(this.aiSessionPath(run), AI_REQUEST_OPTIONS);
                if (!this.aiCanPoll(run)) return;
                const { state } = this.readAiSession(data, run);
                if (run.state === 'ready' && state !== 'ready' && state !== 'stopped') throw new Error();
                this.applyAiSessionState(run, state);
                if (!this.aiCanPoll(run)) return;
                const interval = state === 'ready' ? AI_STATUS_INTERVAL : AI_START_POLL_INTERVAL;
                this.aiStatusTimer = setTimeout(() => this.checkAiStatus(run), interval);
            } catch (error) {
                if (this.aiCanPoll(run)) this.failAiRun(error, 'Could not verify the AI session status.');
            }
        },
        applyAiSessionState(run, state) {
            if (state === 'stopped') {
                this.resetAiRun();
                this.aiNotice = 'Session stopped.';
                return;
            }
            run.state = state;
            if (AI_START_STATES.includes(state)) {
                run.elapsedSeconds = Math.floor((performance.now() - run.startedAt) / 1000);
            } else {
                this.clearAiRunTimers();
            }
        },
        async cancelAiSession() {
            const run = this.aiRun;
            if (!run || !this.aiRunIsCurrent(run) || run.state === 'stopping') return;
            run.state = 'stopping';
            this.aiError = '';
            this.clearAiRunTimers();
            // If creation is pending, stop its session when the response arrives.
            if (run.id) await this.stopAiRun(run);
        },
        async stopAiRun(run) {
            try {
                const { data } = await api.post(this.aiSessionPath(run) + '/cancel', null, AI_REQUEST_OPTIONS);
                if (!this.aiRunIsCurrent(run)) return;
                if (data?.id !== run.id || data.state !== 'stopped') throw new Error();
                this.applyAiSessionState(run, 'stopped');
            } catch (error) {
                if (this.aiRunIsCurrent(run)) this.failAiRun(error, 'Could not confirm the AI session stopped.');
            }
        },
        failAiRun(error, message) {
            const status = error.response?.status;
            if (this.aiRun?.id && ![401, 403, 404].includes(status)) {
                // A failed request may have been accepted by the server.
                this.clearAiRunTimers();
                this.aiRun.state = 'uncertain';
                this.aiError = message + ' Retry Stop before starting a new session.';
                return;
            }
            this.resetAiRun();
            if (status === 401 || status === 403) {
                this.aiError = 'Access to the AI session has changed.';
            } else if (status === 404) {
                this.aiError = 'The AI session or profile is no longer available.';
            } else {
                this.aiError = message;
            }
            if ([401, 403, 404, 409].includes(status)) this.fetchAiProfiles();
        },
        resetAiSettings() {
            this.aiSettingsRequest++;
            this.aiTargetsRequest++;
            this.aiSettings = null;
            this.aiSavedSettings = '';
            this.aiSettingsBusy = false;
            this.aiSettingsDenied = false;
            this.aiSettingsNotice = '';
            this.aiSettingsError = '';
            this.aiTargets = [];
            this.aiTargetsBusy = false;
            this.aiTargetsError = '';
        },
        aiSettingsRequestIsCurrent(request, identity) {
            return request === this.aiSettingsRequest && identity === this.aiIdentity && this.aiCanManageSettings;
        },
        onAiSettingsToggle(event) {
            if (!event.target.open) return;
            if (this.aiSettings) this.loadAiTargets();
            else this.loadAiSettings();
        },
        async loadAiSettings() {
            if (!this.aiCanManageSettings || this.aiSettingsBusy) return;
            const request = ++this.aiSettingsRequest;
            const identity = this.aiIdentity;
            this.aiSettingsBusy = true;
            this.aiSettingsError = '';
            this.loadAiTargets();
            try {
                const { data } = await api.get('/admin/ai', AI_REQUEST_OPTIONS);
                if (!this.aiSettingsRequestIsCurrent(request, identity)) return;
                const profiles = this.readAiProfiles(data, true);
                this.aiSettings = {
                    enabled: data.enabled,
                    profiles: profiles.map(({ id, label, indices, provider, target, idle_seconds }) => ({
                        id, label, indices, idle_seconds,
                        key: ++this.aiNextProfileKey,
                        targetChoice: provider === 'mock' ? 'mock' : `${provider}:${target}`
                    }))
                };
                this.aiSavedSettings = serializeAiSettings(data);
            } catch (error) {
                if (this.aiSettingsRequestIsCurrent(request, identity)) {
                    this.failAiSettings(error, 'Could not load AI settings.');
                }
            } finally {
                if (this.aiSettingsRequestIsCurrent(request, identity)) this.aiSettingsBusy = false;
            }
        },
        async loadAiTargets() {
            if (!this.aiCanManageSettings || this.aiTargetsBusy) return;
            const request = ++this.aiTargetsRequest;
            const identity = this.aiIdentity;
            const isCurrent = () => request === this.aiTargetsRequest && identity === this.aiIdentity && this.aiCanManageSettings;
            this.aiTargetsBusy = true;
            this.aiTargetsError = '';
            try {
                const { data } = await api.get('/admin/ai/targets', AI_REQUEST_OPTIONS);
                if (!isCurrent()) return;
                if (!hasAiFields(data, ['targets']) || !Array.isArray(data.targets)) throw new Error();
                const ids = new Set();
                for (const target of data.targets) {
                    if (!hasAiFields(target, ['id', 'provider', 'model', 'activation']) ||
                        !isAiSlug(target.id) || ids.has(target.id) || !['local', 'pull'].includes(target.provider) ||
                        typeof target.model !== 'string' || !target.model || target.model !== target.model.trim() ||
                        [...target.model].length > 200 || /[\p{C}\p{Z}]/u.test(target.model.replace(/ /g, '')) ||
                        !['always', 'wol', 'local'].includes(target.activation)) throw new Error();
                    ids.add(target.id);
                }
                this.aiTargets = data.targets;
            } catch (error) {
                if (!isCurrent()) return;
                if ([401, 403].includes(error.response?.status)) {
                    this.failAiSettings(error, 'Could not load AI targets.');
                    return;
                }
                this.aiTargets = [];
                this.aiTargetsError = 'Could not load AI targets. You can still save with AI sessions disabled.';
            } finally {
                if (isCurrent()) this.aiTargetsBusy = false;
            }
        },
        aiTargetChoice(target) {
            return `${target.provider}:${target.id}`;
        },
        aiTargetAvailable(choice) {
            return choice === 'mock' || this.aiTargets.some(target => this.aiTargetChoice(target) === choice);
        },
        aiTargetLabel(target) {
            const provider = target.provider === 'local' ? 'Local provider' : 'Pull worker';
            const activation = { always: 'Always on', wol: 'Wake on LAN', local: 'Start local service' };
            return `${target.id} · ${target.model} (${provider}, ${activation[target.activation]})`;
        },
        addAiProfile() {
            if (!this.aiCanManageSettings || !this.aiSettings || this.aiSettingsBusy) return;
            this.aiSettings.profiles.push({
                key: ++this.aiNextProfileKey,
                id: '',
                label: '',
                targetChoice: 'mock',
                indices: [],
                idle_seconds: 300
            });
        },
        removeAiProfile(key) {
            if (!this.aiCanManageSettings || !this.aiSettings || this.aiSettingsBusy) return;
            this.aiSettings.profiles = this.aiSettings.profiles.filter(profile => profile.key !== key);
        },
        aiProfileIndexOptions(profile) {
            return [...new Set([...this.aiReadableIndices, ...profile.indices])];
        },
        readAiProfiles(data, admin) {
            const fields = ['id', 'label', 'provider', 'indices'];
            if (admin) fields.push('idle_seconds');
            if (!hasAiFields(data, admin ? ['enabled', 'profiles'] : ['profiles']) ||
                !Array.isArray(data.profiles) || (admin && typeof data.enabled !== 'boolean')) throw new Error();
            for (const profile of data.profiles) {
                const real = profile?.provider !== 'mock';
                if (!hasAiFields(profile, real ? [...fields, admin ? 'target' : 'revision'] : fields)) throw new Error();
                if (real && !admin && (typeof profile.revision !== 'string' ||
                    !/^[a-f0-9]{64}$/.test(profile.revision))) throw new Error();
            }
            // Admins may need to remove an index that is no longer available.
            if (this.validateAiProfiles(data.profiles, false, admin)) throw new Error();
            return data.profiles;
        },
        validateAiProfiles(profiles, checkAccess = true, checkIdle = true) {
            const ids = new Set();
            for (const [position, profile] of profiles.entries()) {
                const field = 'Profile ' + (position + 1);
                if (!isAiSlug(profile.id)) {
                    return field + ' needs an ID of up to 48 lowercase letters, digits and single hyphens between words.';
                }
                if (ids.has(profile.id)) return field + ' needs a unique ID.';
                if (typeof profile.label !== 'string' || !profile.label.trim() || [...profile.label].length > 80 ||
                    /[\p{C}\p{Z}]/u.test(profile.label.replace(/ /g, ''))) {
                    return field + ' needs a printable label of up to 80 characters.';
                }
                if (!['mock', 'local', 'pull'].includes(profile.provider) ||
                    (checkIdle && profile.provider !== 'mock' && !isAiSlug(profile.target))) {
                    return field + ' needs a valid provider or configured target.';
                }
                if (!Array.isArray(profile.indices) || !profile.indices.length ||
                    !profile.indices.every(index => typeof index === 'string' && index.trim()) ||
                    new Set(profile.indices).size !== profile.indices.length ||
                    (checkAccess && profile.indices.some(index => !this.aiReadableIndices.includes(index)))) {
                    return field + ' needs at least one index. Remove any unavailable indices.';
                }
                if (checkIdle && (!Number.isInteger(profile.idle_seconds) || profile.idle_seconds < 60 || profile.idle_seconds > 3600)) {
                    return field + ' needs a whole-number idle timeout from 60 to 3600 seconds.';
                }
                ids.add(profile.id);
            }
            return '';
        },
        aiSettingsPayload() {
            return {
                enabled: this.aiSettings.enabled,
                profiles: this.aiSettings.profiles.map(({ id, label, targetChoice, indices, idle_seconds }) => {
                    const [provider, target] = targetChoice.split(':');
                    const profile = { id: id.trim(), label, provider, indices: indices.slice(), idle_seconds };
                    if (provider === 'local' || provider === 'pull') profile.target = target;
                    return profile;
                })
            };
        },
        async saveAiSettings() {
            if (!this.aiCanManageSettings || !this.aiSettings || this.aiSettingsBusy) return;
            this.aiSettingsNotice = '';
            const payload = this.aiSettingsPayload();
            this.aiSettingsError = this.validateAiProfiles(payload.profiles, payload.enabled);
            if (this.aiSettingsError) return;
            if (payload.enabled && this.aiSettings.profiles.some(profile => !this.aiTargetAvailable(profile.targetChoice))) {
                this.aiSettingsError = 'Choose an available target for each profile before enabling AI sessions.';
                return;
            }
            const serialized = serializeAiSettings(payload);
            if (new TextEncoder().encode(serialized).length > 65536) {
                this.aiSettingsError = 'AI settings exceed the 64 KiB limit. Reduce the number of profiles or indices.';
                return;
            }
            const request = ++this.aiSettingsRequest;
            const identity = this.aiIdentity;
            const run = this.aiRun?.id ? this.aiRun : null;
            this.aiSettingsBusy = true;
            try {
                const { data } = await api.put('/admin/ai', payload, AI_REQUEST_OPTIONS);
                if (!this.aiSettingsRequestIsCurrent(request, identity)) return;
                this.readAiProfiles(data, true);
                if (serializeAiSettings(data) !== serialized) throw new Error();
                if (serialized !== this.aiSavedSettings && run && this.aiRunIsCurrent(run)) {
                    this.resetAiRun();
                    this.aiNotice = 'AI settings changed. Start a new session.';
                }
                this.aiSavedSettings = serialized;
                this.aiSettingsNotice = 'AI settings saved.';
                this.fetchAiProfiles();
            } catch (error) {
                if (this.aiSettingsRequestIsCurrent(request, identity)) {
                    this.failAiSettings(error, 'Could not save AI settings.');
                }
            } finally {
                if (this.aiSettingsRequestIsCurrent(request, identity)) this.aiSettingsBusy = false;
            }
        },
        failAiSettings(error, message) {
            if ([401, 403].includes(error.response?.status)) {
                this.resetAiSettings();
                this.aiSettingsDenied = true;
                this.fetchAiProfiles();
                return;
            }
            this.aiSettingsError = error.response?.status === 400
                ? 'AI settings were rejected. Check the profiles and selected indices.'
                : message;
        }
    }
};
