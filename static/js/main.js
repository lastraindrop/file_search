import { state, config, escapeHtml, getFileName, getFileExt, buildWsUrl, copyToClipboard } from './state.js';
import { bindStaticEvents } from './events.js';
import { initializePanelResizers } from './layout.js';
import * as api from './api.js';
import * as ui from './ui.js';

const App = {
    state,
    config,
    escapeHtml,

    // Request-ordering guards (initialized here so `++` never yields NaN).
    _statsSeq: 0,

    // API Bindings
    ...api,

    // UI Bindings
    ...ui,

    init: async () => {
        ui.setApp(App);
        await App.loadGlobalSettings();
        App.applyTheme(App.state.globalSettings.theme || localStorage.getItem(App.config.storageKeys.theme));
        bindStaticEvents(App);
        initializePanelResizers();
        await App.loadWorkspaces();

        const searchInput = document.getElementById('searchInput');
        let searchTimer;
        if (searchInput) {
            searchInput.addEventListener('input', (e) => {
                clearTimeout(searchTimer);
                searchTimer = setTimeout(
                    () => App.startSearch(true),
                    App.config.ui.searchDebounceMs
                );
            });
            searchInput.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') {
                    e.preventDefault();
                    clearTimeout(searchTimer);
                    App.startSearch();
                }
            });
        }

        // Context Menu Handler
        window.addEventListener('click', () => App.hideContextMenu());
        window.addEventListener('contextmenu', (e) => {
            const target = e.target.closest('[data-path]');
            if (target) {
                e.preventDefault();
                App.showContextMenu(e, target.getAttribute('data-path'));
            }
        });

        // Editor Shortcuts
        const editor = document.getElementById('codeEditor');
        if (editor) {
            editor.addEventListener('keydown', (e) => {
                if (e.key === 'Tab') {
                    e.preventDefault();
                    const start = editor.selectionStart;
                    const end = editor.selectionEnd;
                    editor.value = editor.value.substring(0, start) + "    " + editor.value.substring(end);
                    editor.selectionStart = editor.selectionEnd = start + 4;
                }
                if (e.ctrlKey && e.key === 's') {
                    e.preventDefault();
                    e.stopPropagation();
                    // Only save (exit edit mode) when currently editing; the
                    // first Ctrl+S must not toggle INTO edit mode.
                    if (App.state.isEditing) App.toggleEdit();
                }
            });
        }

        // Global Shortcuts
        window.addEventListener('keydown', (e) => {
            if (e.ctrlKey && e.key === 's') {
                if (App.state.isEditing) {
                    e.preventDefault();
                    App.toggleEdit();
                }
            }
            if (e.altKey && (e.key === '1' || e.key === '2' || e.key === '3')) {
                const sections = ['fileTree', 'searchResults', 'favorites'];
                App.toggleSection(sections[parseInt(e.key)-1]);
            }
            if (e.key === '?' && !['INPUT', 'TEXTAREA'].includes(document.activeElement.tagName)) {
                const helpModal = document.getElementById('helpModal');
                if (helpModal) bootstrap.Modal.getOrCreateInstance(helpModal).show();
            }
            if (e.key === 'Escape') {
                App.hideContextMenu();
                App.closeSearchOverlay();
                App.hideFileNote();
            }
        });

        // Restore search settings from localStorage
        const savedExcludes = localStorage.getItem(App.config.storageKeys.excludes);
        const excludeIn = document.getElementById('excludeInput');
        if (savedExcludes && excludeIn) excludeIn.value = savedExcludes;
        App.restoreSearchUiState();

        ['searchMode', 'searchIncludeDirs', 'searchCaseSensitive', 'searchInverse', 'excludeInput', 'searchInput']
            .forEach((id) => {
                const el = document.getElementById(id);
                if (!el) return;
                const eventType = el.tagName === 'INPUT' && el.type === 'text' ? 'input' : 'change';
                el.addEventListener(eventType, () => {
                    App.persistSearchUiState();
                    App.updateWorkspaceSummary();
                });
            });

        // Restore sidebar state
        const sidebar = document.getElementById('workspaceSidebar');
        if (sidebar) sidebar.style.width = App.config.ui.sidebarWidths.collapsed;
        const sidebarState = localStorage.getItem(App.config.storageKeys.sidebarExpanded);
        if (sidebarState === 'true') App.toggleSidebar();

        // Auto-load last project if exists
        const lastProj = localStorage.getItem(App.config.storageKeys.lastProjectPath);
        if (lastProj) {
            const pathInput = document.getElementById('projectPath');
            if (pathInput) pathInput.value = lastProj;
            App.openProject();
        }

        // Close search overlay on outside click
        document.addEventListener('click', (e) => {
            const overlay = document.getElementById('searchOverlay');
            if (overlay && overlay.style.display !== 'none') {
                if (!overlay.contains(e.target) && !e.target.closest('#searchInput') && !e.target.closest('#btnStopSearch') && !e.target.closest('[data-action="startSearch"]')) {
                    App.closeSearchOverlay();
                }
            }
        });

        const actionConfirm = document.getElementById('actionModalConfirm');
        if (actionConfirm) {
            actionConfirm.addEventListener('click', async () => {
                if (!App.state.actionModalHandler) return;
                if (actionConfirm.disabled) return;
                actionConfirm.disabled = true;
                try {
                    await App.state.actionModalHandler();
                } finally {
                    const modalEl = document.getElementById('actionModal');
                    if (modalEl && modalEl.classList.contains('show')) {
                        actionConfirm.disabled = false;
                    }
                }
            });
        }
        App.updateWorkspaceSummary();
    },

    applyTheme: (theme) => {
        const activeTheme = theme === 'light' ? 'light' : 'dark';
        document.documentElement.dataset.theme = activeTheme;
        localStorage.setItem(App.config.storageKeys.theme, activeTheme);
        const button = document.getElementById('btnTheme');
        if (button) {
            button.innerText = activeTheme === 'light' ? 'Dark' : 'Light';
            button.setAttribute('aria-pressed', String(activeTheme === 'light'));
            button.title = `Switch to ${activeTheme === 'light' ? 'dark' : 'light'} theme`;
        }
        if (window.mermaid) {
            window.mermaid.initialize({
                startOnLoad: false,
                theme: activeTheme === 'light' ? 'default' : 'dark',
            });
        }
    },

    toggleTheme: async () => {
        const nextTheme = document.documentElement.dataset.theme === 'light' ? 'dark' : 'light';
        App.applyTheme(nextTheme);
        App.state.globalSettings = { ...App.state.globalSettings, theme: nextTheme };
        try {
            await api.saveGlobalSettings({ theme: nextTheme });
        } catch (e) {
            ui.showToast('Theme is saved locally; server sync failed.', 'warning');
        }
    },

    toggleSidebar: () => {
        const sb = document.getElementById('workspaceSidebar');
        if (!sb) return;
        App.state.isSidebarExpanded = !App.state.isSidebarExpanded;
        sb.style.width = App.state.isSidebarExpanded
            ? App.config.ui.sidebarWidths.expanded
            : App.config.ui.sidebarWidths.collapsed;
        localStorage.setItem(
            App.config.storageKeys.sidebarExpanded,
            App.state.isSidebarExpanded
        );
        // Re-render sidebar items in-place without network call
        ui.renderWorkspaces(App._lastWorkspacesData || { pinned: [], recent: [] });
    },

    loadWorkspaces: async () => {
        try {
            const data = await api.loadWorkspaces();
            if (data.config_warning && !App._lastWorkspacesData?.config_warning) {
                ui.showToast(data.config_warning, 'danger');
            }
            App._lastWorkspacesData = data;
            ui.renderWorkspaces(data);
        } catch (e) {
            console.error(e);
            ui.showToast(e.message, 'danger');
        }
    },

    togglePin: async () => {
        if (!App.state.projectPath) return;
        try {
            const data = await api.togglePin(App.state.projectPath);
            ui.updatePinUI(data.is_pinned);
            await App.loadWorkspaces();
        } catch (e) { ui.showToast("Pin failed: " + e.message, 'danger'); }
    },

    openProject: async (path = null) => {
        const p = path || document.getElementById('projectPath').value.trim();
        if (!p) return;
        // Generation guard: interleaved opens must not graft project A's
        // config onto project B's tree.
        const requestSeq = ++App.state.openProjectSeq;

        // Cancel any in-flight search: an old socket must not keep streaming
        // the previous project's results into the newly opened workspace.
        App.stopSearchInFlight();

        // Flush the debounced staging write BEFORE reloading: openProject
        // re-reads staging_list from the server, and a pending add/remove
        // within the 500ms debounce window would otherwise be reverted
        // (the same race categorizeStaged already fixed with flushNow()).
        await App.syncStagingToBackend.flushNow();
        if (requestSeq !== App.state.openProjectSeq) return;

        App.state.selectedFiles.clear();
        App.updateBulkUI();
        App.state.currentFile = null;
        App.state.isEditing = false;
        const fileControls = document.getElementById('fileControls');
        if (fileControls) fileControls.style.display = 'none';
        App.clearPreviewPane();

        try {
            const data = await api.openProject(p);
            if (requestSeq !== App.state.openProjectSeq) return;
            App.state.projectPath = p;
            const pathInput = document.getElementById('projectPath');
            if (pathInput) pathInput.value = p;
            localStorage.setItem(App.config.storageKeys.lastProjectPath, p);

            App.state.projConfig = await api.fetchProjectConfig(p);
            if (requestSeq !== App.state.openProjectSeq) return;
            App.state.collectionProfiles = App.state.projConfig.collection_profiles || {};

            // Restore UI Settings from Config
            if (App.state.projConfig.excludes) {
                const exInput = document.getElementById('excludeInput');
                if (exInput) exInput.value = App.state.projConfig.excludes;
            }
            if (App.state.projConfig.search_settings) {
                const searchSettings = App.state.projConfig.search_settings;
                const modeSelect = document.getElementById('searchMode');
                if (modeSelect) modeSelect.value = searchSettings.mode || 'smart';
                const caseCb = document.getElementById('searchCaseSensitive');
                if (caseCb) caseCb.checked = Boolean(searchSettings.case_sensitive);
                const invCb = document.getElementById('searchInverse');
                if (invCb) invCb.checked = Boolean(searchSettings.inverse);
                const dirCb = document.getElementById('searchIncludeDirs');
                if (dirCb) dirCb.checked = Boolean(searchSettings.include_dirs);
            }
            App.persistSearchUiState();

            App.updateTemplateList();
            App.updateProfileList();
            App.state.staging = new Set(App.state.projConfig.staging_list || []);

            const rootContainer = document.getElementById('fileTreeRoot');
            if (rootContainer) {
                rootContainer.innerHTML = '<div class="skeleton-tree-item"><div class="skeleton skeleton-icon"></div><div class="skeleton skeleton-line medium" style="flex:1"></div></div>';
                const rootTree = ui.renderTree(data, { initialExpand: true });
                rootContainer.innerHTML = '';
                rootContainer.appendChild(rootTree);
            }
            ui.renderStaging();
            ui.renderFavorites();
            ui.renderActions();
            await App.loadWorkspaces();
            ui.updateWorkspaceSummary();

            ui.showToast(`Opened project: ${data.name}`);
        } catch (e) { ui.showToast("Error: " + e.message, 'danger'); }
    },

    refreshProject: async () => {
        if (!App.state.projectPath) return;
        await App.saveSettings();
        await App.openProject(App.state.projectPath);
    },

    saveSettings: async () => {
        if (!App.state.projectPath) return;
        try {
            const searchSettings = App.getSearchUiSettings();
            await api.saveProjectSettings(App.state.projectPath, {
                excludes: searchSettings.excludes,
                search_settings: {
                    mode: searchSettings.mode,
                    case_sensitive: searchSettings.caseSensitive,
                    inverse: searchSettings.inverse,
                    include_dirs: searchSettings.includeDirs
                }
            });
            App.persistSearchUiState();
        } catch (e) { console.warn("Auto-save settings failed", e); }
    },

    loadGlobalSettings: async () => {
        try {
            App.state.globalSettings = await api.fetchGlobalSettings();
        } catch (e) { console.error("Failed to load global settings", e); }
    },

    showGlobalSettings: async () => {
        await App.loadGlobalSettings();
        const s = App.state.globalSettings || {};
        document.getElementById('set-preview-limit').value = s.preview_limit_mb || 1;
        document.getElementById('set-token-threshold').value = s.token_threshold || App.config.defaults.tokenThreshold;
        document.getElementById('set-token-ratio').value = s.token_ratio || App.config.defaults.tokenRatio;
        document.getElementById('set-allowed-exts').value = s.allowed_extensions || "";
        document.getElementById('set-noise-reducer').checked = Boolean(s.enable_noise_reducer);
        bootstrap.Modal.getOrCreateInstance(document.getElementById('settingsModal')).show();
    },

    saveGlobalSettings: async () => {
        // parseFloat('') -> NaN -> JSON null on the wire; guard every numeric
        // input so an empty field falls back to the documented default instead
        // of being sent as null (which the backend treats as "unchanged").
        const rawLimit = parseFloat(document.getElementById('set-preview-limit').value);
        const body = {
            preview_limit_mb: Number.isFinite(rawLimit) ? rawLimit : 1,
            token_threshold: parseInt(document.getElementById('set-token-threshold').value || App.config.defaults.tokenThreshold, 10),
            token_ratio: (() => {
                const raw = parseFloat(document.getElementById('set-token-ratio').value);
                return Number.isFinite(raw) ? raw : App.config.defaults.tokenRatio;
            })(),
            allowed_extensions: document.getElementById('set-allowed-exts').value,
            enable_noise_reducer: document.getElementById('set-noise-reducer').checked
        };
        try {
            await api.saveGlobalSettings(body);
            App.state.globalSettings = { ...App.state.globalSettings, ...body };
            App.updateStats();
            ui.showToast("Global settings saved successfully");
            const modalInstance = bootstrap.Modal.getInstance(document.getElementById('settingsModal'));
            if (modalInstance) modalInstance.hide();
        } catch (e) { ui.showToast("Failed to save settings: " + e.message, 'danger'); }
    },

    showProjectSettings: () => {
        const cfg = App.state.projConfig || {};
        document.getElementById('proj-excludes').value = cfg.excludes || '';
        document.getElementById('proj-max-search-size').value = cfg.max_search_size_mb || 10;

        const toolsEditor = document.getElementById('proj-tools-editor');
        toolsEditor.innerHTML = '';
        Object.entries(cfg.custom_tools || {}).forEach(([name, tmpl]) => {
            toolsEditor.appendChild(App._createKeyValueRow('tool', name, tmpl));
        });

        const catEditor = document.getElementById('proj-categories-editor');
        catEditor.innerHTML = '';
        Object.entries(cfg.quick_categories || {}).forEach(([name, dir]) => {
            catEditor.appendChild(App._createKeyValueRow('category', name, dir));
        });

        const tmplEditor = document.getElementById('proj-templates-editor');
        tmplEditor.innerHTML = '';
        Object.entries(cfg.prompt_templates || {}).forEach(([name, text]) => {
            tmplEditor.appendChild(App._createKeyValueRow('template', name, text));
        });

        bootstrap.Modal.getOrCreateInstance(document.getElementById('projectSettingsModal')).show();
    },

    _createKeyValueRow: (prefix, key, value) => {
        const row = document.createElement('div');
        row.className = 'd-flex gap-1 mb-1 align-items-center';
        const safeId = `${prefix}_${key}`.replace(/[^a-zA-Z0-9_-]/g, '_');
        row.id = `kv-row-${safeId}`;
        row.innerHTML = `
            <input type="text" class="form-control form-control-sm bg-dark text-white border-secondary kv-key" style="width:30%" value="${App.escapeHtml(key)}" placeholder="Name">
            <input type="text" class="form-control form-control-sm bg-dark text-white border-secondary kv-value" style="width:55%" value="${App.escapeHtml(value)}" placeholder="Value">
            <button class="btn btn-sm btn-link text-danger p-0" type="button" data-action="removeKeyValueRow" aria-label="Remove entry">&times;</button>
        `;
        return row;
    },

    addToolEntry: () => {
        const editor = document.getElementById('proj-tools-editor');
        const idx = editor.children.length;
        editor.appendChild(App._createKeyValueRow('tool', `tool_${idx}`, ''));
    },

    addCategoryEntry: () => {
        const editor = document.getElementById('proj-categories-editor');
        const idx = editor.children.length;
        editor.appendChild(App._createKeyValueRow('category', `cat_${idx}`, ''));
    },

    addTemplateEntry: () => {
        const editor = document.getElementById('proj-templates-editor');
        const idx = editor.children.length;
        editor.appendChild(App._createKeyValueRow('template', `tmpl_${idx}`, ''));
    },

    saveProjectSettings: async () => {
        const readKvRows = (containerId) => {
            const rows = document.querySelectorAll(`#${containerId} .d-flex`);
            const result = {};
            rows.forEach((row) => {
                const inputs = row.querySelectorAll('input');
                if (inputs.length >= 2) {
                    const key = inputs[0].value.trim();
                    const val = inputs[1].value.trim();
                    if (key && val) result[key] = val;
                }
            });
            return result;
        };

        const settings = {
            excludes: document.getElementById('proj-excludes').value,
            max_search_size_mb: parseInt(document.getElementById('proj-max-search-size').value, 10) || 10,
            custom_tools: readKvRows('proj-tools-editor'),
            quick_categories: readKvRows('proj-categories-editor'),
            prompt_templates: readKvRows('proj-templates-editor'),
        };

        try {
            await api.saveProjectSettings(App.state.projectPath, settings);
            const modalInstance = bootstrap.Modal.getInstance(document.getElementById('projectSettingsModal'));
            if (modalInstance) modalInstance.hide();
            ui.showToast("Project settings saved");
            await App.openProject(App.state.projectPath);
        } catch (e) { ui.showToast("Failed to save project settings: " + e.message, 'danger'); }
    },

    previewFile: async (path) => {
        if (App.state.isEditing) {
            // Re-clicking the SAME file must also confirm: _doPreviewFile
            // re-fetches from disk and would discard unsaved edits silently.
            const sameFile = App.state.currentFile === path;
            ui.showActionModal({
                title: 'Unsaved Changes',
                confirmText: 'Discard',
                bodyHtml: `<p>Discard unsaved changes and ${sameFile ? 'reload this file' : 'switch file'}?</p>`,
                onConfirm: async () => {
                    App.state.isEditing = false;
                    ui.closeActionModal();
                    App._doPreviewFile(path);
                }
            });
            return;
        }
        App._doPreviewFile(path);
    },

    _doPreviewFile: async (path) => {

        App.state.currentFile = path;
        App.state.isEditing = false;
        App.state.currentFileEditable = false;
        const requestId = ++App.state.previewRequestId;
        document.getElementById('fileControls').style.display = 'inline-flex';
        const editButton = document.getElementById('btnEditSave');
        editButton.innerText = 'Edit';
        editButton.disabled = true;
        editButton.title = 'Loading file preview';
        document.getElementById('codeEditor').style.display = 'none';
        document.getElementById('preBlock').style.display = 'block';

        const fileName = getFileName(path);
        document.getElementById('currentFileName').innerText = fileName;
        ui.updateFileMetaUI(path);

        const codeEl = document.getElementById('codePreview');
        codeEl.innerText = "Loading...";

        try {
            const data = await api.fetchContent(path);
            if (requestId !== App.state.previewRequestId || App.state.currentFile !== path) return;
            App.state.rawContent = data.content;
            App.state.currentFileEditable = !data.is_binary && !data.is_truncated;
            editButton.disabled = !App.state.currentFileEditable;
            editButton.title = App.state.currentFileEditable
                ? ''
                : (data.is_binary ? 'Binary files cannot be edited' : 'Large previews cannot be edited');

            const ext = getFileExt(path);
            codeEl.className = 'hljs h-100 d-block p-4';

            if (ext === 'md') {
                const rawHtml = marked.parse(data.content);
                if (typeof DOMPurify !== 'undefined') {
                    codeEl.innerHTML = DOMPurify.sanitize(rawHtml);
                } else {
                    codeEl.innerText = data.content;
                }
                codeEl.classList.remove('hljs');
            } else if (ext === 'mermaid') {
                codeEl.innerHTML = `<div class="mermaid">${App.escapeHtml(data.content)}</div>`;
                await mermaid.run({ nodes: [codeEl.querySelector('.mermaid')] });
                codeEl.classList.remove('hljs');
            } else {
                codeEl.innerText = data.content;
                hljs.highlightElement(codeEl);
            }
        } catch (e) {
            if (requestId !== App.state.previewRequestId || App.state.currentFile !== path) return;
            codeEl.innerText = "Error loading file: " + e.message;
        }
    },

    clearPreviewPane: () => {
        // Blank the preview + file header after the underlying file moved or
        // vanished, so stale content is not read as the new state.
        const nameEl = document.getElementById('currentFileName');
        if (nameEl) nameEl.innerText = '';
        const codeEl = document.getElementById('codePreview');
        if (codeEl) codeEl.innerText = '';
        const editor = document.getElementById('codeEditor');
        if (editor) editor.value = '';
        App.state.rawContent = '';
        App.state.currentFileEditable = false;
    },

    copyPath: async () => {
        if (!App.state.currentFile) return;
        try {
            const ok = await copyToClipboard(App.state.currentFile);
            if (!ok) throw new Error('Clipboard unavailable');
            const btn = document.getElementById('btnCopyPath');
            if (btn) {
                // Persist the original label in a data attribute: a second
                // click within the 1s window would otherwise capture
                // "Copied" as the "original" and stick forever.
                if (!btn.dataset.origLabel) btn.dataset.origLabel = btn.innerText;
                btn.innerText = 'Copied';
                clearTimeout(App._copyPathTimer);
                App._copyPathTimer = setTimeout(() => {
                    btn.innerText = btn.dataset.origLabel;
                }, 1000);
            }
            ui.showToast("Path copied", 'success');
        } catch (e) { ui.showToast("Failed to copy path", 'danger'); }
    },

    showFileNote: () => {
        if (!App.state.currentFile) return;
        const notes = App.state.projConfig.notes || {};
        let note = notes[App.state.currentFile] || "";
        document.getElementById('noteInput').value = note;
        document.getElementById('noteOverlay').style.display = 'block';
    },

    hideFileNote: () => { document.getElementById('noteOverlay').style.display = 'none'; },

    saveFileNote: async () => {
        const note = document.getElementById('noteInput').value.trim();
        try {
            await api.saveFileNote(App.state.projectPath, App.state.currentFile, note);
            // The read path defaults missing notes to {}; mirror that here so
            // a config payload without the key cannot report a false failure
            // after the server has already persisted the note.
            if (!App.state.projConfig.notes) App.state.projConfig.notes = {};
            App.state.projConfig.notes[App.state.currentFile] = note;
            App.hideFileNote();
            ui.showToast("Note saved", 'success');
        } catch (e) { ui.showToast("Save failed: " + e.message, 'danger'); }
    },

    archiveStaging: async () => {
        if (App.state.staging.size === 0) {
            ui.showToast("Select files first.", 'warning');
            return;
        }

        ui.showActionModal({
            title: 'Archive staged files',
            confirmText: 'Archive',
            bodyHtml: `
                <label class="form-label small text-muted">Archive name</label>
                <input type="text" id="archiveNameInput" class="form-control bg-dark text-white border-secondary"
                    value="${App.escapeHtml(App.config.defaults.archiveName)}">
            `,
            onConfirm: async () => {
                const name = document.getElementById('archiveNameInput').value.trim();
                if (!name) {
                    ui.showToast("Archive name is required", 'warning');
                    return;
                }
                const btn = document.getElementById('btnArchiveSelection');
                const originalText = btn.innerText;
                try {
                    btn.innerText = 'Archiving...';
                    btn.disabled = true;
                    await api.archiveFiles(App.state.projectPath, Array.from(App.state.staging), name);
                    ui.closeActionModal();
                    ui.showToast(`Archived to ${name}`, 'success');
                    ui.showOperationSummary({
                        title: 'Archive created',
                        completed: App.state.staging.size,
                        details: name,
                    });
                } catch (e) { ui.showToast(e.message, 'danger'); }
                finally {
                    btn.innerText = originalText;
                    btn.disabled = false;
                }
            }
        });
    },

    updateTemplateList: () => {
        const select = document.getElementById('promptTemplate');
        if (!select) return;
        const templates = App.state.projConfig.prompt_templates || {};
        select.innerHTML = '<option value="">None (Standard)</option>';
        Object.keys(templates).forEach(name => {
            const opt = document.createElement('option');
            opt.value = name; opt.innerText = name;
            select.appendChild(opt);
        });
    },

    updateProfileList: () => {
        const select = document.getElementById('pathProfileSelect');
        if (!select) return;
        const profiles = App.state.collectionProfiles;
        select.innerHTML = '<option value="">Custom...</option>';
        Object.keys(profiles).forEach(name => {
            const opt = document.createElement('option');
            opt.value = name; opt.innerText = name;
            select.appendChild(opt);
        });
    },

    applyProfile: () => {
        const name = document.getElementById('pathProfileSelect').value;
        if (!name) return;
        const prof = App.state.collectionProfiles[name];
        if (prof) {
            document.getElementById('pathFilePrefix').value = prof.prefix || "";
            document.getElementById('pathDirSuffix').value = prof.suffix || "";
            document.getElementById('pathSep').value = prof.sep || "\\n";
        }
    },

    renameFile: async () => {
        if (!App.state.currentFile) return;
        const oldName = getFileName(App.state.currentFile);
        ui.showActionModal({
            title: 'Rename file',
            confirmText: 'Rename',
            bodyHtml: `
                <label class="form-label small text-muted">New name</label>
                <input type="text" id="renameFileInput" class="form-control bg-dark text-white border-secondary"
                    value="${App.escapeHtml(oldName)}">
            `,
            onConfirm: async () => {
                const newName = document.getElementById('renameFileInput').value.trim();
                if (!newName || newName === oldName) {
                    ui.closeActionModal();
                    return;
                }
                try {
                    await api.renameFile(App.state.projectPath, App.state.currentFile, newName);
                    ui.closeActionModal();
                    ui.showToast("Renamed successfully");
                    App.openProject();
                    App.state.currentFile = null;
                    document.getElementById('fileControls').style.display = 'none';
                    // The preview pane still shows the old file: clear it so
                    // stale content is not mistaken for the renamed file.
                    App.clearPreviewPane();
                } catch (e) { ui.showToast("Rename failed: " + e.message, 'danger'); }
            }
        });
    },

    deleteFile: async (path = App.state.currentFile) => {
        if (!path) return;
        const targetPath = path;
        const projectPath = App.state.projectPath;
        ui.showActionModal({
            title: 'Delete file',
            confirmText: 'Delete',
            bodyHtml: `<p class="mb-0">Delete <strong>${App.escapeHtml(getFileName(targetPath))}</strong>? This cannot be undone.</p>`,
            onConfirm: async () => {
                try {
                    await api.deleteFiles(projectPath, [targetPath]);
                    ui.closeActionModal();
                    App.openProject();
                    if (App.state.currentFile === targetPath) {
                        App.state.currentFile = null;
                        document.getElementById('fileControls').style.display = 'none';
                        App.clearPreviewPane();
                    }
                    ui.showToast("File deleted", 'success');
                    ui.showOperationSummary({ title: 'File deleted', completed: 1 });
                } catch (e) { ui.showToast("Delete failed: " + e.message, 'danger'); }
            }
        });
    },

    copyFile: async (path = null) => {
        const src = path || App.state.currentFile;
        if (!src) return ui.showToast("Select a file or folder first", 'warning');
        if (!App.state.projectPath) return ui.showToast("Open a project first", 'warning');

        ui.showActionModal({
            title: 'Copy file or folder',
            confirmText: 'Copy',
            bodyHtml: `
                <div class="small text-muted mb-2">Copy <strong>${App.escapeHtml(getFileName(src))}</strong> into another project directory.</div>
                <label class="form-label small text-muted">Destination directory</label>
                <input type="text" id="copyDestinationInput" class="form-control bg-dark text-white border-secondary"
                    placeholder="Destination directory path">
            `,
            onConfirm: async () => {
                const dstDir = document.getElementById('copyDestinationInput').value.trim();
                if (!dstDir) return ui.showToast("Destination directory is required", 'warning');
                try {
                    const data = await api.copyFile(src, dstDir, App.state.projectPath);
                    ui.closeActionModal();
                    ui.showToast(`Copied to ${(data.new_paths && data.new_paths[0]) || dstDir}`, 'success');
                    ui.showOperationSummary({
                        title: 'Copy complete',
                        completed: data.new_paths?.length || 0,
                        details: dstDir,
                    });
                    App.refreshProject();
                } catch (e) { ui.showToast("Copy failed: " + e.message, 'danger'); }
            }
        });
    },

    extractArchive: async (zipPath = null) => {
        const stagedZip = Array.from(App.state.staging).find((p) => getFileExt(p) === 'zip');
        const initialZip = zipPath || (getFileExt(App.state.currentFile) === 'zip' ? App.state.currentFile : stagedZip) || '';
        if (!App.state.projectPath) return ui.showToast("Open a project first", 'warning');

        ui.showActionModal({
            title: 'Extract ZIP archive',
            confirmText: 'Extract',
            bodyHtml: `
                <div class="mb-3">
                    <label class="form-label small text-muted">ZIP archive path</label>
                    <input type="text" id="extractZipInput" class="form-control bg-dark text-white border-secondary"
                        value="${App.escapeHtml(initialZip)}" placeholder="Archive path">
                </div>
                <div class="mb-0">
                    <label class="form-label small text-muted">Destination directory</label>
                    <input type="text" id="extractDestinationInput" class="form-control bg-dark text-white border-secondary"
                        placeholder="Destination directory path">
                </div>
            `,
            onConfirm: async () => {
                const archivePath = document.getElementById('extractZipInput').value.trim();
                const dstDir = document.getElementById('extractDestinationInput').value.trim();
                if (!archivePath || !dstDir) return ui.showToast("Archive and destination are required", 'warning');
                try {
                    const data = await api.extractArchive(archivePath, dstDir, App.state.projectPath);
                    const count = data.extracted_paths ? data.extracted_paths.length : 0;
                    ui.closeActionModal();
                    ui.showToast(`Extracted ${count} entries`, 'success');
                    ui.showOperationSummary({
                        title: 'Extraction complete',
                        completed: count,
                        details: dstDir,
                    });
                    App.refreshProject();
                } catch (e) { ui.showToast("Extract failed: " + e.message, 'danger'); }
            }
        });
    },

    batchRename: async () => {
        const files = Array.from(App.state.selectedFiles);
        if (files.length === 0) return ui.showToast("Select files first", 'warning');

        ui.showActionModal({
            title: 'Batch rename',
            confirmText: 'Preview',
            bodyHtml: `
                <div class="mb-3">
                    <label class="form-label small text-muted">Regex pattern</label>
                    <input type="text" id="batchRenamePattern" class="form-control bg-dark text-white border-secondary"
                        placeholder="e.g. ^IMG_(\\d+)">
                </div>
                <div class="mb-0">
                    <label class="form-label small text-muted">Replacement</label>
                    <input type="text" id="batchRenameReplacement" class="form-control bg-dark text-white border-secondary"
                        placeholder="e.g. Photo_$1">
                </div>
            `,
            onConfirm: async () => {
                const pattern = document.getElementById('batchRenamePattern').value;
                const replacement = document.getElementById('batchRenameReplacement').value;
                if (!pattern) {
                    ui.showToast("Pattern is required", 'warning');
                    return;
                }

                try {
                    const dryData = await api.batchRename(App.state.projectPath, files, pattern, replacement, true);
                    const previewHtml = dryData.results.map(
                        (r) => `<div class="small mb-1">${App.escapeHtml(getFileName(r.old))} &rarr; ${App.escapeHtml(getFileName(r.new))} <span class="text-muted">[${App.escapeHtml(r.status)}]</span></div>`
                    ).join('');
                    ui.showActionModal({
                        title: 'Confirm batch rename',
                        confirmText: 'Rename',
                        bodyHtml: `<div class="small text-muted mb-2">Preview of changes</div>${previewHtml || '<div class="small">No matching files.</div>'}`,
                        onConfirm: async () => {
                            await api.batchRename(App.state.projectPath, files, pattern, replacement, false);
                            ui.closeActionModal();
                            ui.showToast("Batch rename completed!");
                            ui.showOperationSummary({ title: 'Batch rename complete', completed: files.length });
                            App.state.selectedFiles.clear();
                            App.updateBulkUI();
                            App.refreshProject();
                        }
                    });
                } catch (e) { ui.showToast("Batch rename failed: " + e.message, 'danger'); }
            }
        });
    },

    startSearch: (silent = false) => {
        if (!App.state.projectPath) return;
        const query = document.getElementById('searchInput').value;

        if (!query.trim()) {
            // Debounced input events fire while the user is still typing (or
            // clearing the box): only explicit triggers (button/Enter) should
            // warn about an empty query.
            if (silent === true) return;
            ui.showToast("Enter a search query first.", "warning");
            return;
        }

        const generation = ++App.state.searchGeneration;
        const settings = App.getSearchUiSettings();
        App.persistSearchUiState();
        ui.updateWorkspaceSummary();

        document.getElementById('btnStopSearch').style.display = 'inline-block';

        const leftPanel = document.getElementById('section-searchResults');
        if (leftPanel) leftPanel.style.display = 'block';
        const leftToggle = document.getElementById('toggle-searchResults');
        if (leftToggle) leftToggle.innerHTML = '&#9662;';

        const leftList = document.getElementById('searchResultsList');
        if (leftList) leftList.innerHTML = '';
        App.state.searchResults = [];
        ui.clearVirtualSearchResults();

        const overlay = document.getElementById('searchOverlay');
        const list = document.getElementById('searchOverlayList');
        const count = document.getElementById('searchOverlayCount');
        overlay.style.display = 'flex';
        list.innerHTML = '<div class="empty-state"><div class="empty-state-icon skeleton" style="width:24px;height:24px;border-radius:50%"></div><div class="empty-state-text">Searching...</div></div>';
        count.innerText = '...';

        const excludeInput = document.getElementById('excludeInput');
        const excludesVal = excludeInput ? excludeInput.value.trim() : '';

        const wsUrl = buildWsUrl(config.endpoints.wsSearch, {
            path: App.state.projectPath,
            query: query,
            mode: settings.mode,
            inverse: settings.inverse,
            case_sensitive: settings.caseSensitive,
            include_dirs: settings.includeDirs,
            excludes: excludesVal
        });

        if (App.state.socket) App.state.socket.close();
        const sock = new WebSocket(wsUrl);
        App.state.socket = sock;
        let resultCount = 0;
        let completed = false;
        sock.onopen = () => {
            if (App.state.socket === sock && App.state.searchGeneration === generation) list.innerHTML = '';
        };
        sock.onmessage = (event) => {
            if (App.state.socket !== sock || App.state.searchGeneration !== generation) return;
            let data;
            try { data = JSON.parse(event.data); } catch { return; }
            if (data.status === "DONE") {
                completed = true;
                if (resultCount === 0) {
                    list.innerHTML = '<div class="empty-state"><div class="empty-state-icon">&#128269;</div><div class="empty-state-text">No results found</div></div>';
                }
                count.innerText = `${resultCount} results`;
                document.getElementById('btnStopSearch').style.display = 'none';
                return sock.close();
            }
            if (data.status === "ERROR") {
                completed = true;
                list.innerHTML = `<div class="text-center p-3 text-danger">${App.escapeHtml(data.msg || 'Search error')}</div>`;
                count.innerText = 'Error';
                document.getElementById('btnStopSearch').style.display = 'none';
                return sock.close();
            }
            resultCount++;
            count.innerText = `${resultCount} results`;
            App.state.searchResults.push(data);
            ui.renderVirtualSearchResults(App.state.searchResults);
        };
        sock.onerror = () => {
            if (App.state.socket !== sock || App.state.searchGeneration !== generation) return;
            completed = true;
            list.innerHTML = '<div class="empty-state"><div class="empty-state-icon">&#128268;</div><div class="empty-state-text">Search connection failed</div></div>';
            count.innerText = 'Error';
            document.getElementById('btnStopSearch').style.display = 'none';
            // Only clear the reference if it still points at THIS socket;
            // otherwise a newer search's socket would be nulled.
            if (App.state.socket === sock) App.state.socket = null;
        };
        sock.onclose = () => {
            if (App.state.socket === sock && App.state.searchGeneration === generation) {
                App.state.socket = null;
                document.getElementById('btnStopSearch').style.display = 'none';
                // A server close without DONE/ERROR (e.g. handshake
                // rejection) must not leave the skeleton "Searching..." UI.
                if (!completed) {
                    list.innerHTML = '<div class="empty-state"><div class="empty-state-icon">&#9888;</div><div class="empty-state-text">Search connection closed unexpectedly</div></div>';
                    count.innerText = resultCount ? `${resultCount} results` : 'Disconnected';
                }
            }
        };
    },

    stopSearchInFlight: () => {
        // Invalidate any running search without touching the overlay: used by
        // openProject before the results state is rebuilt from scratch.
        App.state.searchGeneration++;
        if (App.state.socket) {
            App.state.socket.close();
            App.state.socket = null;
        }
        const btn = document.getElementById('btnStopSearch');
        if (btn) btn.style.display = 'none';
    },

    stopSearch: () => {
        App.state.searchGeneration++;
        if (App.state.socket) {
            App.state.socket.close();
            App.state.socket = null;
        }
        document.getElementById('btnStopSearch').style.display = 'none';
        const count = document.getElementById('searchOverlayCount');
        // Count from state, not DOM: the virtual list only renders the
        // visible slice, so querySelectorAll would undercount real results.
        count.innerText = `${App.state.searchResults.length} results (stopped)`;
    },

    closeSearchOverlay: () => {
        App.state.searchGeneration++;
        if (App.state.socket) {
            App.state.socket.close();
            App.state.socket = null;
        }
        document.getElementById('searchOverlay').style.display = 'none';
        document.getElementById('btnStopSearch').style.display = 'none';
    },

    categorizeStaged: async (catName) => {
        if (App.state.staging.size === 0) return ui.showToast("Add files to staging first.", 'warning');
        try {
            const data = await api.categorizeFiles(App.state.projectPath, Array.from(App.state.staging), catName);
            ui.showToast(`✅ Successfully moved ${data.moved_count} files to ${catName}`, 'success');
            const failed = new Set(data.failed_paths || []);
            ui.showOperationSummary({
                title: 'Categorization complete',
                completed: data.moved_count,
                skipped: failed.size,
                details: catName,
                level: failed.size ? 'warning' : 'success',
            });
            App.state.staging = failed;
            ui.renderStaging();
            // Flush the debounced staging write BEFORE reloading the
            // project: refreshProject() re-reads staging_list from the
            // server, and the 500ms debounce would otherwise let the old
            // (pre-categorization) list overwrite the UI.
            await App.syncStagingToBackend.flushNow();
            await App.refreshProject();
        } catch (e) { ui.showToast("Error: " + e.message, 'danger'); }
    },

    executeToolOnStaged: async (toolName) => {
        if (App.state.staging.size === 0) return ui.showToast("Add files to staging first.", 'warning');
        // Re-entrancy guard: a double click would otherwise start two
        // parallel runNext chains that interleave output and overwrite each
        // other's activeToolSocket/activePid state.
        if (App.state.toolRunInFlight) {
            return ui.showToast("A tool run is already in progress.", 'warning');
        }
        App.state.toolRunInFlight = true;

        const modalWrapper = document.getElementById('toolResultModal');
        const modalBody = document.getElementById('toolResultModalBody');
        const modalHeader = document.querySelector('#toolResultModal .modal-header');

        const bsModal = bootstrap.Modal.getOrCreateInstance(modalWrapper);
        bsModal.show();

        const paths = Array.from(App.state.staging);
        modalBody.innerHTML = `<div class="p-4 text-center">Preparing to execute ${App.escapeHtml(toolName)} on ${paths.length} items...</div>`;

        let stopBtn = document.getElementById('btnStopTool');
        if (!stopBtn) {
            stopBtn = document.createElement('button');
            stopBtn.id = 'btnStopTool';
            stopBtn.className = 'btn btn-outline-danger btn-sm ms-auto me-3';
            stopBtn.innerText = '🛑 Stop';
            stopBtn.addEventListener('click', () => App.terminateProcess());
            modalHeader.insertBefore(stopBtn, modalHeader.lastElementChild);
        }
        stopBtn.style.display = 'none';

        // M2: track the active tool socket + a cancellation flag so closing
        // the modal mid-run aborts the recursive runNext chain and closes the
        // in-flight socket instead of leaking it and continuing to write into
        // a hidden modal.
        let cancelled = false;
        App.state.activeToolSocket = null;
        const onModalHidden = () => {
            cancelled = true;
            if (App.state.activeToolSocket) {
                try { App.state.activeToolSocket.close(); } catch { /* noop */ }
                App.state.activeToolSocket = null;
            }
            App.state.activePid = null;
            stopBtn.style.display = 'none';
        };
        modalWrapper.addEventListener('hidden.bs.modal', onModalHidden, { once: true });

        const runNext = async (index) => {
            if (cancelled) return;
            if (index >= paths.length) {
                modalBody.innerHTML += `<div class="p-3 border-top border-secondary text-success fw-bold">All ${paths.length} tasks completed.</div>`;
                const bsToolModal = bootstrap.Modal.getInstance(modalWrapper);
                if (bsToolModal) bsToolModal.hide();
                ui.showActionModal({
                    title: 'Tasks Complete',
                    confirmText: 'Clear Staging',
                    bodyHtml: `<p>All ${paths.length} tasks finished successfully. Clear the staging list?</p>`,
                    onConfirm: async () => {
                        App.state.staging.clear();
                        ui.renderStaging();
                        App.syncStagingToBackend();
                        ui.closeActionModal();
                    }
                });
                return;
            }

            const path = paths[index];
            const fileName = getFileName(path);
            const logId = `tool-log-${index}`;

            modalBody.innerHTML += `<div class="p-2 border-bottom border-secondary x-small text-muted bg-dark">(${index+1}/${paths.length}) Executing on: ${App.escapeHtml(fileName)}</div>
                                   <pre id="${logId}" class="m-0 p-3" style="background:#000; color:#0f0; font-family:monospace; min-height:150px; white-space:pre-wrap; font-size: 12px;"></pre>`;

            const outputDiv = document.getElementById(logId);
            const wsUrl = buildWsUrl(config.endpoints.wsExecute, {
                project_path: App.state.projectPath,
                tool_name: toolName,
                path: path
            });

            return new Promise((resolve) => {
                if (cancelled) { resolve(); return; }
                const socket = new WebSocket(wsUrl);
                App.state.activeToolSocket = socket;
                socket.onmessage = (event) => {
                    let data;
                    try { data = JSON.parse(event.data); } catch { return; }
                    if (data.pid) {
                        App.state.activePid = data.pid;
                        stopBtn.style.display = 'block';
                    }
                    if (data.out && outputDiv) {
                        outputDiv.innerText += data.out;
                        outputDiv.scrollTop = outputDiv.scrollHeight;
                        modalWrapper.querySelector('.modal-body').scrollTop = modalWrapper.querySelector('.modal-body').scrollHeight;
                    }
                    // Backend failures arrive as {"status":"ERROR","msg":...}.
                    const errMsg = data.error || (data.status === 'ERROR' ? (data.msg || 'Execution failed') : null);
                    if (data.exit_code !== undefined || data.status === "DONE" || errMsg) {
                        stopBtn.style.display = 'none';
                        App.state.activePid = null;
                        if (App.state.activeToolSocket === socket) App.state.activeToolSocket = null;
                        if (errMsg && outputDiv) outputDiv.innerText += `\nERROR: ${errMsg}`;
                        if (data.exit_code !== undefined) outputDiv.innerText += `\n[Process exited with code: ${data.exit_code}]`;
                        socket.close();
                        resolve();
                    }
                };
                socket.onerror = () => {
                    if (App.state.activeToolSocket === socket) App.state.activeToolSocket = null;
                    if (outputDiv) outputDiv.innerText += '\n[Connection error]';
                    resolve();
                };
                // A server close without DONE/ERROR (e.g. auth rejection
                // close code 4001) must also unblock the chain.
                socket.onclose = () => {
                    if (App.state.activeToolSocket === socket) App.state.activeToolSocket = null;
                    resolve();
                };
            }).then(() => runNext(index + 1));
        };

        await runNext(0);
        App.state.toolRunInFlight = false;
    },

    terminateProcess: async () => {
        if (!App.state.activePid) return;
        try {
            const data = await api.terminateProcess(App.state.activePid);
            // The endpoint answers 200 with {"status":"error"} for unknown/
            // reused PIDs; surface that instead of a false "signal sent".
            if (data && data.status === 'error') {
                ui.showToast("Termination failed: " + (data.msg || 'unknown error'), 'danger');
            } else {
                ui.showToast("Termination signal sent");
            }
        } catch (e) { ui.showToast("Termination failed: " + e.message, 'danger'); }
    },

    addToStaging: () => {
        if (!App.state.currentFile) return;
        App.state.staging.add(App.state.currentFile);
        ui.renderStaging();
        App.syncStagingToBackend();
    },

    addTag: async () => {
        if (!App.state.currentFile || !App.state.projectPath) return;
        ui.showActionModal({
            title: 'Add Tag',
            confirmText: 'Add',
            bodyHtml: '<input type="text" id="tagInputField" class="form-control form-control-sm" placeholder="Enter tag name..." autofocus>',
            onConfirm: async () => {
                const tag = document.getElementById('tagInputField')?.value?.trim();
                if (!tag) return;
                try {
                    await api.manageTag(App.state.projectPath, App.state.currentFile, tag, 'add');
                    if (!App.state.projConfig.tags) App.state.projConfig.tags = {};
                    if (!App.state.projConfig.tags[App.state.currentFile]) App.state.projConfig.tags[App.state.currentFile] = [];
                    if (!App.state.projConfig.tags[App.state.currentFile].includes(tag)) {
                        App.state.projConfig.tags[App.state.currentFile].push(tag);
                    }
                    ui.updateFileMetaUI(App.state.currentFile);
                    ui.closeActionModal();
                } catch (e) { ui.showToast('Tag add failed: ' + e.message, 'danger'); }
            }
        });
    },

    removeTag: async (tag) => {
        if (!App.state.currentFile || !App.state.projectPath) return;
        try {
            await api.manageTag(App.state.projectPath, App.state.currentFile, tag, 'remove');
            const tags = App.state.projConfig.tags?.[App.state.currentFile];
            if (tags) {
                const idx = tags.indexOf(tag);
                if (idx !== -1) tags.splice(idx, 1);
            }
            ui.updateFileMetaUI(App.state.currentFile);
        } catch (e) { ui.showToast('Tag remove failed: ' + e.message, 'danger'); }
    },

    removeFromStaging: (path) => {
        App.state.staging.delete(path);
        ui.renderStaging();
        App.syncStagingToBackend();
    },

    syncStagingToBackend: (() => {
        let timer = null;
        const flush = async () => {
            if (!App.state.projectPath) return;
            try {
                await api.saveProjectSettings(App.state.projectPath, { "staging_list": Array.from(App.state.staging) });
            } catch (e) { console.warn("Staging sync failed", e); }
        };
        const schedule = () => {
            if (!App.state.projectPath) return;
            if (timer) clearTimeout(timer);
            timer = setTimeout(() => { timer = null; flush(); }, 500);
        };
        // flushNow() awaits pending changes ONLY if a write is actually scheduled (timer !== null).
        // If no local write is scheduled, do not overwrite fresh server-side updates (e.g. stageAll)
        // with stale local staging sets.
        schedule.flushNow = async () => {
            if (timer !== null) {
                clearTimeout(timer);
                timer = null;
                await flush();
            }
        };
        schedule.cancel = () => {
            if (timer !== null) {
                clearTimeout(timer);
                timer = null;
            }
        };
        return schedule;
    })(),

    addToFavorites: async () => {
        if (!App.state.currentFile) return;
        const select = document.getElementById('favGroupSelect');
        let group = "Default";
        if (select && select.value) group = select.value;
        await App.toggleFavorite(App.state.currentFile, 'add', group);
    },

    createFile: () => {
        if (!App.state.projectPath) return ui.showToast('Open a project first', 'warning');
        ui.showActionModal({
            title: 'New File',
            confirmText: 'Create',
            bodyHtml: `
                <input type="text" id="newFileName" class="form-control form-control-sm mb-2" placeholder="filename.ext">
                <div class="form-check">
                    <input class="form-check-input" type="checkbox" id="newFileIsDir">
                    <label class="form-check-label small text-muted" for="newFileIsDir">Create as folder</label>
                </div>
            `,
            onConfirm: async () => {
                const name = document.getElementById('newFileName')?.value?.trim();
                const isDir = document.getElementById('newFileIsDir')?.checked || false;
                if (!name) return ui.showToast('Name is required', 'warning');
                try {
                    const current = App.state.currentFile;
                    const separator = current ? Math.max(current.lastIndexOf('/'), current.lastIndexOf('\\')) : -1;
                    const parent = separator >= 0 ? current.slice(0, separator) : App.state.projectPath;
                    const data = await api.createFile(parent, name, isDir);
                    ui.showToast(`Created ${name}`);
                    App.refreshProject();
                    ui.closeActionModal();
                } catch (e) { ui.showToast('Create failed: ' + e.message, 'danger'); }
            }
        });
    },

    toggleFavorite: async (path, action, group = null) => {
        if (!group) group = document.getElementById('favGroupSelect').value || "Default";
        try {
            await api.toggleFavorite(App.state.projectPath, path, action, group);
            if (!App.state.projConfig.groups) App.state.projConfig.groups = {};
            if (!App.state.projConfig.groups[group]) App.state.projConfig.groups[group] = [];
            if (action === 'add') {
                if (!App.state.projConfig.groups[group].includes(path)) App.state.projConfig.groups[group].push(path);
                ui.showToast("⭐ Added to favorites");
            } else {
                App.state.projConfig.groups[group] = App.state.projConfig.groups[group].filter(p => p !== path);
                ui.showToast("Removed from favorites");
            }
            ui.renderFavorites();
        } catch (e) { ui.showToast(e.message, 'danger'); }
    },

    updateStats: async () => {
        if (App._statsTimer) clearTimeout(App._statsTimer);
        App._statsTimer = setTimeout(App._updateStatsImpl, 300);
        ui.updateWorkspaceSummary();
    },

    _updateStatsImpl: async () => {
        const seq = ++App._statsSeq;
        const count = App.state.staging.size;
        const label = document.getElementById('tokenEstimate');
        if (!label) return;

        if (count === 0) {
            label.innerText = "0 Tokens";
            label.classList.remove('pulse-warning', 'bg-warning', 'bg-danger', 'text-dark');
            label.classList.add('bg-info');
            return;
        }

        try {
            const data = await api.fetchStats(App.state.projectPath, Array.from(App.state.staging));
            // A slow response for an older staging state must not overwrite
            // the badge computed for the newest one.
            if (seq !== App._statsSeq) return;
            const threshold = (App.state.globalSettings && App.state.globalSettings.token_threshold)
                || App.config.defaults.tokenThreshold;
            label.innerText = `${data.file_count} Files | ${data.total_tokens.toLocaleString()} Tokens`;
            label.classList.remove('bg-info', 'bg-warning', 'bg-danger', 'pulse-warning', 'text-dark');

            if (data.total_tokens > threshold) {
                label.classList.add('bg-danger', 'pulse-warning');
                label.title = "CRITICAL: Token Count Exceeds Budget!";
            } else if (data.total_tokens > threshold * 0.7) {
                label.classList.add('bg-warning', 'text-dark');
                label.title = "Warning: High Token Count";
            } else {
                label.classList.add('bg-info');
                label.title = "Tokens within budget";
            }
        } catch (e) {
            label.innerText = `${count} Items`;
            label.classList.remove('pulse-warning');
        }
    },

    generateContext: async () => {
        if (App.state.staging.size === 0) return;
        const templateName = document.getElementById('promptTemplate').value;
        const btn = document.getElementById('btnGenerateContext');
        const originalText = btn.innerText;
        btn.innerText = "Generating...";
        btn.disabled = true;

        try {
            const format = document.getElementById('exportFormat').value;
            const includeBlueprint = document.getElementById('includeBlueprint')?.checked || false;
            const data = await api.generateContext({
                files: Array.from(App.state.staging),
                project_path: App.state.projectPath,
                template_name: templateName,
                export_format: format,
                include_blueprint: includeBlueprint
            });
            const ok = await copyToClipboard(data.content);
            if (!ok) throw new Error('Clipboard unavailable');
            ui.showToast("Context copied", 'success');
        } catch (e) { ui.showToast("Failed to generate context: " + e.message, 'danger'); }
        finally {
            btn.innerText = originalText;
            btn.disabled = false;
        }
    },

    toggleEdit: async () => {
        if (!App.state.currentFile) return;
        const editor = document.getElementById('codeEditor');
        const preview = document.getElementById('preBlock');
        const btn = document.getElementById('btnEditSave');

        if (!App.state.isEditing) {
            if (!App.state.currentFileEditable) {
                return ui.showToast('This preview cannot be edited safely', 'warning');
            }
            App.state.isEditing = true;
            editor.value = App.state.rawContent;
            editor.style.display = 'block';
            preview.style.display = 'none';
            btn.innerText = 'Save';
        } else {
            try {
                await api.saveFileContent(App.state.currentFile, editor.value);
                App.state.isEditing = false;
                editor.style.display = 'none';
                preview.style.display = 'block';
                btn.innerText = 'Edit';
                App.previewFile(App.state.currentFile);
                ui.showToast("File saved", 'success');
            } catch (e) { ui.showToast("Save failed: " + e.message, 'danger'); }
        }
    },

    toggleSelectAll: (checked) => {
        App.state.selectedFiles.clear();
        // Tree nodes exist in the DOM, but search results live in a virtual
        // list where only the visible slice is rendered. Only file nodes have
        // checkboxes; directories and the project root itself must never be selected.
        const domItems = document.querySelectorAll('.tree-node[data-node-type="file"][data-path], .list-group-item[data-path]');
        domItems.forEach(item => {
            const path = item.getAttribute('data-path');
            if (path) {
                if (checked) App.state.selectedFiles.add(path);
                const cb = item.querySelector('.form-check-input');
                if (cb) cb.checked = checked;
            }
        });
        const searchSection = document.getElementById('section-searchResults');
        if (searchSection && searchSection.style.display !== 'none' && App.state.searchResults.length) {
            App.state.searchResults.forEach(r => {
                if (r && r.path && checked) App.state.selectedFiles.add(r.path);
            });
        }
        App.updateBulkUI();
    },

    updateBulkUI: () => {
        const count = App.state.selectedFiles.size;
        const countLabel = document.getElementById('selectedCount');
        if (countLabel) countLabel.innerText = `${count} selected`;
        // The bulk bar stays visible (Select-All must be reachable at zero
        // selection); the destructive buttons are disabled instead.
        const bulkButtons = document.querySelectorAll('#bulkActionButtons button');
        bulkButtons.forEach(btn => { btn.disabled = count === 0; });
        const selectAllCb = document.getElementById('selectAllCb');
        if (selectAllCb) {
            const domItems = document.querySelectorAll('.tree-node[data-node-type="file"][data-path], .list-group-item[data-path]');
            const selectablePaths = new Set();
            domItems.forEach(item => {
                const path = item.getAttribute('data-path');
                if (path) selectablePaths.add(path);
            });
            const searchSection = document.getElementById('section-searchResults');
            if (searchSection && searchSection.style.display !== 'none' && App.state.searchResults.length) {
                App.state.searchResults.forEach(r => { if (r && r.path) selectablePaths.add(r.path); });
            }
            let selectable = selectablePaths.size;
            let selected = 0;
            selectablePaths.forEach(path => {
                if (App.state.selectedFiles.has(path)) selected++;
            });
            selectAllCb.indeterminate = selectable > 0 && selected > 0 && selected < selectable;
            selectAllCb.checked = selectable > 0 && selected === selectable;
        }
    },

    bulkStage: () => {
        if (App.state.selectedFiles.size === 0) return;
        App.state.selectedFiles.forEach(path => App.state.staging.add(path));
        const selectAllCb = document.getElementById('selectAllCb');
        if (selectAllCb) selectAllCb.checked = false;
        ui.renderStaging();
        App.syncStagingToBackend();
        App.state.selectedFiles.clear();
        App.updateBulkUI();
        ui.showToast("✅ Added selected items to staging");
    },

    bulkDelete: async () => {
        if (App.state.selectedFiles.size === 0) return;
        ui.showActionModal({
            title: 'Delete selected files',
            confirmText: 'Delete',
            bodyHtml: `<p class="mb-0">Delete <strong>${App.state.selectedFiles.size}</strong> files forever? This cannot be undone.</p>`,
            onConfirm: async () => {
                try {
                    const selectedCount = App.state.selectedFiles.size;
                    await api.deleteFiles(App.state.projectPath, Array.from(App.state.selectedFiles));
                    ui.closeActionModal();
                    App.state.selectedFiles.clear();
                    App.updateBulkUI();
                    App.openProject();
                    ui.showToast("Batch delete successful.");
                    ui.showOperationSummary({ title: 'Batch delete complete', completed: selectedCount });
                } catch (e) { ui.showToast("Bulk delete failed: " + e.message, 'danger'); }
            }
        });
    },

    bulkMove: async () => {
        if (App.state.selectedFiles.size === 0) return;
        ui.showActionModal({
            title: 'Move selected files',
            confirmText: 'Move',
            bodyHtml: `
                <label class="form-label small text-muted">Destination directory (within the project)</label>
                <input type="text" id="bulkMoveInput" class="form-control bg-dark text-white border-secondary"
                    placeholder="Destination directory path">
            `,
            onConfirm: async () => {
                const dstDir = document.getElementById('bulkMoveInput').value.trim();
                if (!dstDir) return;
                try {
                    const data = await api.moveFiles(Array.from(App.state.selectedFiles), dstDir);
                    ui.closeActionModal();
                    ui.showToast(`Batch Move: ${data.new_paths.length} items moved.`);
                    ui.showOperationSummary({
                        title: 'Batch move complete',
                        completed: data.new_paths?.length || 0,
                        skipped: data.skipped?.length || 0,
                        details: dstDir,
                        level: data.skipped?.length ? 'warning' : 'success',
                    });
                    App.state.selectedFiles.clear();
                    App.updateBulkUI();
                    App.openProject();
                } catch (e) { ui.showToast("Move failed: " + e.message, 'danger'); }
            }
        });
    },

    bulkCopy: async () => {
        if (App.state.selectedFiles.size === 0) return;
        if (!App.state.projectPath) return ui.showToast("Open a project first", 'warning');
        ui.showActionModal({
            title: 'Copy selected files',
            confirmText: 'Copy',
            bodyHtml: `
                <p class="small text-muted mb-2">Copy <strong>${App.state.selectedFiles.size}</strong> file(s) into another project directory.</p>
                <label class="form-label small text-muted">Destination directory</label>
                <input type="text" id="bulkCopyInput" class="form-control bg-dark text-white border-secondary"
                    placeholder="Destination directory path">
            `,
            onConfirm: async () => {
                const dstDir = document.getElementById('bulkCopyInput').value.trim();
                if (!dstDir) return ui.showToast("Destination directory is required", 'warning');
                App._showProgress();
                let poller = null;
                try {
                    const files = Array.from(App.state.selectedFiles);
                    const { task_id: taskId } = await api.newProgressTask(files.length);
                    poller = App._pollProgress(taskId, files.length, 'Copying');
                    const [data, progress] = await Promise.all([
                        api.copyFile(files, dstDir, App.state.projectPath, taskId),
                        poller.promise,
                    ]);
                    if (progress.status !== 'done') throw new Error(progress.message || 'Copy failed');
                    ui.closeActionModal();
                    const count = data.new_paths ? data.new_paths.length : 0;
                    ui.showToast(`Copied ${count} item(s).`, 'success');
                    ui.showOperationSummary({ title: 'Batch copy complete', completed: count, details: dstDir });
                    App.state.selectedFiles.clear();
                    App.updateBulkUI();
                    App.openProject();
                } catch (e) {
                    if (poller) poller.cancel();
                    ui.showToast("Batch copy failed: " + e.message, 'danger');
                }
                finally { App._hideProgress(); }
            }
        });
    },

    bulkExtract: async () => {
        if (App.state.selectedFiles.size === 0) return;
        if (!App.state.projectPath) return ui.showToast("Open a project first", 'warning');
        const allSelected = Array.from(App.state.selectedFiles);
        const zips = allSelected.filter(p => getFileExt(p) === 'zip');
        if (zips.length === 0) {
            ui.showToast("No ZIP files selected", 'warning');
            return;
        }
        const ignored = allSelected.length - zips.length;
        ui.showActionModal({
            title: 'Extract selected archives',
            confirmText: 'Extract',
            bodyHtml: `
                <p class="small text-muted mb-2">Extract <strong>${zips.length}</strong> ZIP archive(s).${ignored > 0 ? ` <span class="text-warning">${ignored} non-ZIP item(s) will be ignored.</span>` : ''}</p>
                <label class="form-label small text-muted">Destination directory</label>
                <input type="text" id="bulkExtractInput" class="form-control bg-dark text-white border-secondary"
                    placeholder="Destination directory path">
            `,
            onConfirm: async () => {
                const dstDir = document.getElementById('bulkExtractInput').value.trim();
                if (!dstDir) return ui.showToast("Destination directory is required", 'warning');
                App._showProgress();
                let extracted = 0;
                try {
                    for (const [index, zip] of zips.entries()) {
                        const { task_id: taskId } = await api.newProgressTask(1);
                        const poller = App._pollProgress(taskId, 1, `Extracting ${index + 1}/${zips.length}`);
                        try {
                            const data = await api.extractArchive(zip, dstDir, App.state.projectPath, taskId);
                            const progress = await poller.promise;
                            if (progress.status !== 'done') {
                                throw new Error(progress.message || 'Extraction failed');
                            }
                            extracted += data.extracted_paths ? data.extracted_paths.length : 0;
                        } catch (innerE) {
                            poller.cancel();
                            throw innerE;
                        }
                        App._updateProgress(((index + 1) / zips.length) * 100, `${index + 1}/${zips.length} Extracted...`);
                    }
                    ui.closeActionModal();
                    ui.showToast(`Extracted ${extracted} entries from ${zips.length} archive(s).`, 'success');
                    ui.showOperationSummary({
                        title: 'Batch extraction complete',
                        completed: extracted,
                        skipped: ignored,
                        details: `${zips.length} archive(s)`,
                        level: ignored ? 'warning' : 'success',
                    });
                    App.state.selectedFiles.clear();
                    App.updateBulkUI();
                    App.openProject();
                } catch (e) {
                    ui.showToast("Extract failed: " + e.message, 'danger');
                } finally {
                    App._hideProgress();
                }
            }
        });
    },

    _pollProgress: (taskId, total, label = 'Processing') => {
        // Returns { promise, cancel } so callers can stop the interval when
        // the owning operation fails (prevents a leaked 400ms poller when the
        // backend never reaches a terminal status). A maxAttempts safety cap
        // guarantees termination even if the caller forgets to cancel.
        let intervalId = null;
        let stopped = false;
        let inFlight = false;
        App.state.activeProgressTask = taskId;
        const cancel = () => {
            stopped = true;
            if (intervalId !== null) clearInterval(intervalId);
            if (App.state.activeProgressTask === taskId) App.state.activeProgressTask = null;
        };
        const promise = new Promise((resolve) => {
            let attempts = 0;
            const maxAttempts = 1800; // ~12 min at 400ms
            intervalId = setInterval(async () => {
                if (stopped || inFlight) return;
                inFlight = true;
                attempts++;
                try {
                    const prog = await api.getProgress(taskId);
                    if (stopped || App.state.activeProgressTask !== taskId) return;
                    const done = prog.done || 0;
                    const progressTotal = prog.total || total;
                    const message = prog.message || '';
                    const pct = progressTotal > 0 ? Math.min((done / progressTotal) * 100, 100) : 0;
                    const inner = document.getElementById('operationProgressBar');
                    if (inner) {
                        inner.style.width = pct + '%';
                        inner.innerText = `${done}/${progressTotal} ${message || label}...`;
                    }
                    if (prog.status === 'done' || prog.status === 'failed' || prog.status === 'error' || done >= progressTotal) {
                        cancel();
                        resolve(prog);
                    } else if (attempts >= maxAttempts) {
                        cancel();
                        resolve({ status: 'error', message: 'Progress polling timed out' });
                    }
                } catch (e) {
                    cancel();
                    resolve({ status: 'error', message: e.message });
                } finally { inFlight = false; }
            }, 400);
        });
        return { promise, cancel };
    },

    _showProgress: () => {
        const bar = document.getElementById('operationProgress');
        if (bar) {
            bar.style.display = 'block';
            const inner = document.getElementById('operationProgressBar');
            if (inner) {
                inner.style.width = '0%';
                inner.innerText = 'Starting...';
            }
        }
    },

    _hideProgress: () => {
        const bar = document.getElementById('operationProgress');
        if (bar) {
            bar.style.display = 'none';
            const inner = document.getElementById('operationProgressBar');
            if (inner) { inner.style.width = '0%'; inner.innerText = '0%'; }
        }
    },

    closeOperationSummary: () => ui.hideOperationSummary(),

    _updateProgress: (pct, text = null) => {
        const inner = document.getElementById('operationProgressBar');
        if (inner) {
            inner.style.width = pct + '%';
            inner.innerText = text || (Math.round(pct) + '%');
        }
    },

    clearStaging: () => {
        if (App.state.staging.size === 0) return;
        ui.showActionModal({
            title: 'Clear Staging',
            confirmText: 'Clear All',
            bodyHtml: `<p>Clear the entire staging list (${App.state.staging.size} items)?</p>`,
            onConfirm: async () => {
                App.state.staging.clear();
                ui.renderStaging();
                App.syncStagingToBackend();
                ui.closeActionModal();
                ui.showToast("Staging cleared");
            }
        });
    },

    stageAll: async () => {
        if (!App.state.projectPath) return;
        try {
            const data = await api.stageAll(App.state.projectPath, 'files', true);
            await App.refreshProject();
            ui.showToast(`Staged ${data.added_count} files`);
            ui.showOperationSummary({ title: 'Stage all complete', completed: data.added_count });
        } catch (e) { ui.showToast("Stage All failed: " + e.message, 'danger'); }
    },

    showPathCollector: (paths = null) => {
        App._currentCollectionPaths = paths || Array.from(App.state.staging);
        if (!App._currentCollectionPaths || App._currentCollectionPaths.length === 0) {
            ui.showToast("No files selected or staged!", "warning");
            return;
        }
        const modal = bootstrap.Modal.getOrCreateInstance(document.getElementById('pathCollectorModal'));
        modal.show();
    },

    collectPaths: async () => {
        const paths = App._currentCollectionPaths;
        const mode = document.querySelector('input[name="pathMode"]:checked').value;
        const separator = document.getElementById('pathSep').value;
        const file_prefix = document.getElementById('pathFilePrefix').value;
        const dir_suffix = document.getElementById('pathDirSuffix').value;
        const project_root = App.state.projectPath;

        try {
            const data = await api.collectPaths({
                paths: paths,
                project_root: project_root,
                mode: mode,
                separator: separator,
                file_prefix: file_prefix,
                dir_suffix: dir_suffix
            });
            if (data.result) {
                const ok = await copyToClipboard(data.result);
                if (!ok) throw new Error('Clipboard unavailable');
                ui.showToast(`✅ ${paths.length} paths copied to clipboard!`, "success");
                const modalEl = document.getElementById('pathCollectorModal');
                const modalInstance = bootstrap.Modal.getInstance(modalEl);
                if (modalInstance) modalInstance.hide();
            }
        } catch (e) { ui.showToast("Collection failed: " + e.message, "danger"); }
    },

    openInExplorer: async (path) => {
        try {
            await api.openInOs(App.state.projectPath, path);
        } catch (e) { ui.showToast("Failed to open path: " + e.message, "danger"); }
    },

    openCurrentInExplorer: async () => {
        if (!App.state.currentFile) return;
        await App.openInExplorer(App.state.currentFile);
    },

    showContextMenu: (e, path) => {
        state.contextPath = path;
        const menu = document.getElementById('customContextMenu');
        if (menu) {
            const extractAction = menu.querySelector('[data-context-action="extract"]');
            if (extractAction) extractAction.hidden = getFileExt(path) !== 'zip';
            // Show first so offsetWidth/offsetHeight can be measured (they
            // are 0 while display:none); then clamp to the viewport.
            menu.style.display = 'block';
            menu.style.left = '0px';
            menu.style.top = '0px';
            let left = e.clientX;
            let top = e.clientY;
            const menuW = menu.offsetWidth || 180;
            const menuH = menu.offsetHeight || 200;
            if (left + menuW > window.innerWidth) left = window.innerWidth - menuW - 10;
            if (top + menuH > window.innerHeight) top = window.innerHeight - menuH - 10;
            menu.style.left = Math.max(0, left) + 'px';
            menu.style.top = Math.max(0, top) + 'px';
        }
    },

    hideContextMenu: () => {
        const menu = document.getElementById('customContextMenu');
        if (menu) menu.style.display = 'none';
        state.contextPath = null;
    },

    ctxAction: async (action) => {
        const path = state.contextPath;
        if (!path) return;

        switch (action) {
            case 'stage':
                App.state.staging.add(path);
                ui.renderStaging();
                App.syncStagingToBackend();
                ui.showToast("Added to Staging");
                break;
            case 'fav': {
                const savedFile = App.state.currentFile;
                App.state.currentFile = path;
                try {
                    await App.addToFavorites();
                } finally {
                    // Only restore if unchanged: the user may have previewed
                    // another file while the POST was in flight, and blindly
                    // restoring would desync currentFile from the pane.
                    if (App.state.currentFile === path) {
                        App.state.currentFile = savedFile;
                    }
                }
                break;
            }
            case 'copyPath':
                try {
                    const ok = await copyToClipboard(path);
                    if (!ok) throw new Error('Clipboard unavailable');
                    ui.showToast("Path Copied");
                } catch (_) { ui.showToast("Copy failed", 'danger'); }
                break;
            case 'copyItem':
                await App.copyFile(path);
                break;
            case 'extract':
                await App.extractArchive(path);
                break;
            case 'openOs':
                App.openInExplorer(path);
                break;
            case 'delete': {
                await App.deleteFile(path);
                break;
            }
        }
        App.hideContextMenu();
    },

    persistSearchUiState: () => {
        const settings = App.getSearchUiSettings();
        localStorage.setItem(App.config.storageKeys.excludes, settings.excludes || '');
        localStorage.setItem(App.config.storageKeys.mode, settings.mode);
        localStorage.setItem(App.config.storageKeys.includeDirs, settings.includeDirs);
        localStorage.setItem(App.config.storageKeys.caseSensitive, settings.caseSensitive);
        localStorage.setItem(App.config.storageKeys.inverse, settings.inverse);
    },

    restoreSearchUiState: () => {
        const assignBool = (id, key) => {
            const el = document.getElementById(id);
            if (el) el.checked = localStorage.getItem(key) === 'true';
        };
        assignBool('searchIncludeDirs', App.config.storageKeys.includeDirs);
        assignBool('searchCaseSensitive', App.config.storageKeys.caseSensitive);
        assignBool('searchInverse', App.config.storageKeys.inverse);
        const savedMode = localStorage.getItem(App.config.storageKeys.mode);
        const modeSelect = document.getElementById('searchMode');
        if (savedMode && modeSelect) modeSelect.value = savedMode;
    },

    getSearchUiSettings: () => ({
        mode: document.getElementById('searchMode').value,
        includeDirs: document.getElementById('searchIncludeDirs').checked,
        caseSensitive: document.getElementById('searchCaseSensitive').checked,
        inverse: document.getElementById('searchInverse').checked,
        excludes: document.getElementById('excludeInput').value
    }),

    loadTreeChildren: async (node, childrenContainer) => {
        const data = await api.fetchChildren(node.path);
        childrenContainer.innerHTML = '';

        if (!data.children || data.children.length === 0) {
            childrenContainer.innerHTML = '<div class="empty-state py-2"><div class="small text-muted">Empty folder</div></div>';
            return;
        }

        data.children.forEach((child) => {
            childrenContainer.appendChild(ui.renderTree(child));
        });
    },

    toggleSection: (sectionId) => {
        const body = document.getElementById(`section-${sectionId}`);
        const toggle = document.getElementById(`toggle-${sectionId}`);
        const control = document.querySelector(`[data-action="toggleSection"][data-section="${sectionId}"]`);
        if (!body) return;
        const isHidden = body.style.display === 'none';
        body.style.display = isHidden ? 'block' : 'none';
        if (toggle) toggle.innerHTML = isHidden ? '&#9662;' : '&#9656;';
        if (control) control.setAttribute('aria-expanded', String(isHidden));
    }
};

// Initialize App
document.addEventListener('DOMContentLoaded', () => App.init());
