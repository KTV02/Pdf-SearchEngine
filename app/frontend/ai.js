const AI_REQUEST_OPTIONS = { timeout: 10000 };
const AI_STATUS_INTERVAL = 5000;

const AIManager = {
    data() {
        return {
            aiProfiles: [],
            aiProfileId: '',
            aiIndices: [],
            aiProfileRequest: 0,
            aiRun: null,
            aiStatusTimer: null,
            aiNotice: '',
            aiError: '',
            aiSettings: null,
            aiSavedSettings: '',
            aiSettingsRequest: 0,
            aiSettingsBusy: false,
            aiSettingsDenied: false,
            aiSettingsNotice: '',
            aiSettingsError: '',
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
                this.aiIndices.length && this.aiIndices.every(index => this.aiSelectedProfile.indices.includes(index)));
        },
        aiStatusMessage() {
            const messages = {
                starting: 'Starting simulation…',
                ready: 'Simulation ready.',
                stopping: 'Stopping simulation…',
                uncertain: 'Session status unknown.'
            };
            return this.aiRun ? messages[this.aiRun.state] : this.aiNotice || 'No simulation running.';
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
                else this.aiError = 'Could not refresh AI profiles. Try again later.';
            }
        },
        applyAiProfiles(profiles) {
            this.aiProfiles = profiles;
            const allowed = this.aiSelectedProfile?.indices || [];
            if (this.aiRun && this.aiRun.indices.some(index => !allowed.includes(index))) {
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
            return this.aiRun === run && this.aiIdentity === run.identity;
        },
        resetAiRun() {
            clearTimeout(this.aiStatusTimer);
            this.aiStatusTimer = null;
            this.aiRun = null;
        },
        aiSessionPath(run) {
            return '/ai/sessions/' + encodeURIComponent(run.id);
        },
        async startAiSimulation() {
            if (!this.aiCanStart) return;
            const run = {
                id: '',
                identity: this.aiIdentity,
                indices: this.aiIndices.slice(),
                state: 'starting'
            };
            this.aiRun = run;
            this.aiNotice = '';
            this.aiError = '';
            try {
                const { data } = await api.post('/ai/sessions', {
                    profile_id: this.aiProfileId,
                    indices: run.indices
                }, AI_REQUEST_OPTIONS);
                run.id = data.id;
                if (!this.aiRunIsCurrent(run)) {
                    // A canceled create can still return a session. Release it without starting it.
                    this.releaseAiRun(run);
                    return;
                }
                if (typeof run.id !== 'string' || !run.id) throw new Error();
                await api.post(this.aiSessionPath(run) + '/start', null, AI_REQUEST_OPTIONS);
            } catch (error) {
                if (!this.aiRunIsCurrent(run) || run.state !== 'starting') return;
                this.failAiRun(error, 'Could not start the simulation.');
                return;
            }
            if (this.aiRunIsCurrent(run) && run.state === 'starting') await this.checkAiStatus(run);
        },
        releaseAiRun(run) {
            if (typeof run.id === 'string' && run.id && this.aiIdentity === run.identity) {
                api.post(this.aiSessionPath(run) + '/cancel', null, AI_REQUEST_OPTIONS).catch(() => {});
            }
        },
        async checkAiStatus(run) {
            if (!this.aiRunIsCurrent(run) || !['starting', 'ready'].includes(run.state)) return;
            try {
                const { data } = await api.get(this.aiSessionPath(run), AI_REQUEST_OPTIONS);
                if (!this.aiRunIsCurrent(run) || !['starting', 'ready'].includes(run.state)) return;
                if (data.id !== run.id || !['ready', 'stopped'].includes(data.state)) throw new Error();
                if (data.state === 'stopped') {
                    this.resetAiRun();
                    this.aiNotice = 'Simulation stopped.';
                    return;
                }
                run.state = 'ready';
                this.aiStatusTimer = setTimeout(() => this.checkAiStatus(run), AI_STATUS_INTERVAL);
            } catch (error) {
                if (!this.aiRunIsCurrent(run) || !['starting', 'ready'].includes(run.state)) return;
                this.failAiRun(error, 'Could not verify the simulation status.');
            }
        },
        async cancelAiSimulation() {
            const run = this.aiRun;
            if (!run || !this.aiRunIsCurrent(run) || run.state === 'stopping') return;
            if (!run.id) {
                this.resetAiRun();
                this.aiNotice = 'Simulation canceled.';
                return;
            }
            const starting = run.state === 'starting';
            run.state = 'stopping';
            this.aiError = '';
            clearTimeout(this.aiStatusTimer);
            this.aiStatusTimer = null;
            try {
                const { data } = await api.post(this.aiSessionPath(run) + '/cancel', null, AI_REQUEST_OPTIONS);
                if (!this.aiRunIsCurrent(run)) return;
                if (data?.id !== run.id || data.state !== 'stopped') throw new Error();
                this.resetAiRun();
                this.aiNotice = starting ? 'Simulation canceled.' : 'Simulation stopped.';
            } catch (error) {
                if (this.aiRunIsCurrent(run)) this.failAiRun(error, 'Could not confirm the simulation stopped.');
            }
        },
        failAiRun(error, message) {
            const status = error.response?.status;
            if (this.aiRun?.id && ![401, 403, 404].includes(status)) {
                // A failed request may have been accepted by the server.
                this.aiRun.state = 'uncertain';
                this.aiError = message + ' Retry Stop before starting a new session.';
                return;
            }
            this.resetAiRun();
            if (status === 401 || status === 403) {
                this.aiError = 'Access to the AI simulation has changed.';
            } else if (status === 404) {
                this.aiError = 'The AI session or profile is no longer available.';
            } else {
                this.aiError = message;
            }
            if ([401, 403, 404, 409].includes(status)) this.fetchAiProfiles();
        },
        resetAiSettings() {
            this.aiSettingsRequest++;
            this.aiSettings = null;
            this.aiSavedSettings = '';
            this.aiSettingsBusy = false;
            this.aiSettingsDenied = false;
            this.aiSettingsNotice = '';
            this.aiSettingsError = '';
        },
        aiSettingsRequestIsCurrent(request, identity) {
            return request === this.aiSettingsRequest && identity === this.aiIdentity && this.aiCanManageSettings;
        },
        onAiSettingsToggle(event) {
            if (event.target.open && !this.aiSettings) this.loadAiSettings();
        },
        async loadAiSettings() {
            if (!this.aiCanManageSettings || this.aiSettingsBusy) return;
            const request = ++this.aiSettingsRequest;
            const identity = this.aiIdentity;
            this.aiSettingsBusy = true;
            this.aiSettingsError = '';
            try {
                const { data } = await api.get('/admin/ai', AI_REQUEST_OPTIONS);
                if (!this.aiSettingsRequestIsCurrent(request, identity)) return;
                const profiles = this.readAiProfiles(data, true);
                this.aiSettings = {
                    enabled: data.enabled,
                    profiles: profiles.map(profile => ({ ...profile, key: ++this.aiNextProfileKey }))
                };
                this.aiSavedSettings = JSON.stringify(this.aiSettingsPayload());
            } catch (error) {
                if (this.aiSettingsRequestIsCurrent(request, identity)) {
                    this.failAiSettings(error, 'Could not load AI settings.');
                }
            } finally {
                if (this.aiSettingsRequestIsCurrent(request, identity)) this.aiSettingsBusy = false;
            }
        },
        addAiProfile() {
            if (!this.aiCanManageSettings || !this.aiSettings || this.aiSettingsBusy) return;
            this.aiSettings.profiles.push({
                key: ++this.aiNextProfileKey,
                id: '',
                label: '',
                provider: 'mock',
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
            if (!Array.isArray(data?.profiles) || (admin && typeof data.enabled !== 'boolean') ||
                Object.keys(data).length !== (admin ? 2 : 1)) throw new Error();
            for (const profile of data.profiles) {
                if (typeof profile?.id !== 'string' || typeof profile.label !== 'string' ||
                    profile.provider !== 'mock' || !Array.isArray(profile.indices) ||
                    !profile.indices.every(name => typeof name === 'string' && name.trim()) ||
                    new Set(profile.indices).size !== profile.indices.length ||
                    Object.keys(profile).length !== (admin ? 5 : 4)) throw new Error();
            }
            // Admins may need to remove an index that is no longer available.
            if (this.validateAiProfiles(data.profiles, false, admin)) throw new Error();
            return data.profiles;
        },
        validateAiProfiles(profiles, checkAccess = true, checkIdle = true) {
            const ids = new Set();
            for (const [position, profile] of profiles.entries()) {
                const field = 'Profile ' + (position + 1);
                if (profile.id.length > 48 || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(profile.id)) {
                    return field + ' needs an ID of up to 48 lowercase letters, digits and single hyphens between words.';
                }
                if (ids.has(profile.id)) return field + ' needs a unique ID.';
                if (!profile.label.trim() || [...profile.label].length > 80 || /[\p{C}\p{Z}]/u.test(profile.label.replace(/ /g, ''))) {
                    return field + ' needs a printable label of up to 80 characters.';
                }
                if (!profile.indices.length || (checkAccess && profile.indices.some(index => !this.aiReadableIndices.includes(index)))) {
                    return field + ' needs at least one index. Remove any unavailable indices.';
                }
                if (checkIdle && (!Number.isInteger(profile.idle_seconds) || profile.idle_seconds < 60 || profile.idle_seconds > 3600)) {
                    return field + ' needs a whole-number idle timeout from 60 to 3600 seconds.';
                }
                ids.add(profile.id);
            }
            return '';
        },
        aiSettingsPayload(settings = this.aiSettings) {
            return {
                enabled: settings.enabled,
                profiles: settings.profiles.map(({ id, label, indices, idle_seconds }) => ({
                    id: id.trim(),
                    label,
                    provider: 'mock',
                    indices: [...new Set(indices)],
                    idle_seconds
                }))
            };
        },
        async saveAiSettings() {
            if (!this.aiCanManageSettings || !this.aiSettings || this.aiSettingsBusy) return;
            this.aiSettingsNotice = '';
            const payload = this.aiSettingsPayload();
            this.aiSettingsError = this.validateAiProfiles(payload.profiles);
            if (this.aiSettingsError) return;
            const serialized = JSON.stringify(payload);
            if (new TextEncoder().encode(serialized).length > 65536) {
                this.aiSettingsError = 'AI settings exceed the 64 KiB limit. Reduce the number of profiles or indices.';
                return;
            }
            const request = ++this.aiSettingsRequest;
            const identity = this.aiIdentity;
            this.aiSettingsBusy = true;
            try {
                const { data } = await api.put('/admin/ai', payload, AI_REQUEST_OPTIONS);
                if (!this.aiSettingsRequestIsCurrent(request, identity)) return;
                this.readAiProfiles(data, true);
                if (JSON.stringify(this.aiSettingsPayload(data)) !== serialized) throw new Error();
                if (serialized !== this.aiSavedSettings && this.aiRun) {
                    this.releaseAiRun(this.aiRun);
                    this.resetAiRun();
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
