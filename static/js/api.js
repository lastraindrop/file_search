import { config, getApiToken } from './state.js';

try { localStorage.removeItem('fctx_api_token'); } catch (_) {}
let promptShown = false;

export function setApiToken(token) {
    try {
        if (token) sessionStorage.setItem('fctx_api_token', token.trim());
        else sessionStorage.removeItem('fctx_api_token');
        return true;
    } catch (_) { return false; }
}

export async function _fetch(url, options = {}) {
    const headers = { ...(options.headers || {}) };
    const token = getApiToken();
    if (token) headers['X-API-Token'] = token;
    // A hung request must not leave action buttons stuck in their disabled
    // state forever ("Generating…", "Archiving…"): abort after a bounded
    // wait. Callers may pass their own signal to opt out or override.
    const timeoutMs = options.timeoutMs || 120000;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    const { timeoutMs: _ignored, ...fetchOptions } = options;
    try {
        const res = await fetch(url, {
            ...fetchOptions,
            headers,
            signal: options.signal || controller.signal,
        });
        if (!res.ok) {
            let detail = "Unknown error";
            // Read the body ONCE as text: a failed res.json() consumes the
            // stream, and a follow-up res.text() would throw
            // "body stream already read" and mask the real error.
            const raw = await res.text().catch(() => "");
            try {
                const data = JSON.parse(raw);
                detail = data.detail || detail;
            } catch {
                detail = raw || detail;
            }
            // FastAPI 422 validation errors carry an ARRAY of {loc, msg} items;
            // stringifying objects directly would render "[object Object]".
            if (Array.isArray(detail)) {
                detail = detail.map(d => (d && d.msg) ? d.msg : JSON.stringify(d)).join("; ");
            } else if (detail && typeof detail === "object") {
                detail = JSON.stringify(detail);
            }
            if (res.status === 401) {
                if (typeof window !== 'undefined' && !promptShown) {
                    promptShown = true;
                    setTimeout(() => {
                        const token = window.prompt("Authentication required: Please enter your FileCortex API Token (FCTX_API_TOKEN):");
                        if (token?.trim()) {
                            if (setApiToken(token)) window.location.reload();
                            else window.alert("Enable session storage and reload to authenticate.");
                        }
                    }, 50);
                }
            }
            throw new Error(detail);
        }
        return res;
    } catch (e) {
        if (e.name === 'AbortError') {
            throw new Error('Request timed out. The server may still be working; check the server log.');
        }
        throw e;
    } finally {
        clearTimeout(timer);
    }
}

async function _post(url, data) {
    return await _fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(data)
    });
}

async function _postJson(url, data) {
    const res = await _post(url, data);
    return await res.json();
}

export async function loadWorkspaces() {
    try {
        const res = await _fetch(config.endpoints.workspaces);
        return await res.json();
    } catch (e) {
        throw new Error("Failed to load workspaces: " + e.message);
    }
}

export async function openProject(path) {
    return await _postJson(config.endpoints.openProject, { path });
}

export async function fetchProjectConfig(path) {
    const res = await _fetch(`${config.endpoints.projectConfig}?path=${encodeURIComponent(path)}`);
    return await res.json();
}

export async function saveProjectSettings(path, settings) {
    await _post(config.endpoints.projectSettings, { project_path: path, settings });
}

export async function fetchGlobalSettings() {
    const res = await _fetch(config.endpoints.globalSettings);
    return await res.json();
}

export async function saveGlobalSettings(body) {
    await _post(config.endpoints.globalSettings, body);
}

export async function fetchChildren(path) {
    return await _postJson(config.endpoints.fsChildren, { path });
}

export async function fetchContent(path) {
    const res = await _fetch(`${config.endpoints.content}?path=${encodeURIComponent(path)}`);
    return await res.json();
}

export async function saveFileNote(projectPath, filePath, note) {
    await _post(config.endpoints.fileNote, { project_path: projectPath, file_path: filePath, note });
}

export async function archiveFiles(projectRoot, paths, outputName) {
    await _post(config.endpoints.archive, { paths, output_name: outputName, project_root: projectRoot });
}

export async function renameFile(projectPath, oldPath, newName) {
    await _post(config.endpoints.rename, { project_path: projectPath, path: oldPath, new_name: newName });
}

export async function batchRename(projectPath, paths, pattern, replacement, dryRun = true, count = 1) {
    return await _postJson(config.endpoints.batchRename, { project_path: projectPath, paths, pattern, replacement, dry_run: dryRun, count });
}

export async function deleteFiles(projectPath, paths) {
    await _post(config.endpoints.delete, { project_path: projectPath, paths });
}

export async function moveFiles(srcPaths, dstDir) {
    return await _postJson(config.endpoints.move, { src_paths: srcPaths, dst_dir: dstDir });
}

export async function copyFile(src, dstDir, projectRoot, taskId = null) {
    const srcs = Array.isArray(src) ? src : [src];
    const payload = { srcs, dst_dir: dstDir, project_root: projectRoot };
    if (taskId !== null) payload.task_id = taskId;
    return await _postJson(config.endpoints.copy, payload);
}

export async function getProgress(taskId) {
    return await _postJson(config.endpoints.progress, { task_id: taskId });
}

export async function newProgressTask(total) {
    return await _postJson(config.endpoints.progressNew, { total });
}

export async function extractArchive(zipPath, dstDir, projectRoot, taskId = null) {
    const payload = { zip_path: zipPath, dst_dir: dstDir, project_root: projectRoot };
    if (taskId !== null) payload.task_id = taskId;
    return await _postJson(config.endpoints.extract, payload);
}

export async function saveFileContent(path, content) {
    await _post(config.endpoints.save, { path, content });
}

export async function stageAll(projectPath, mode = 'files', applyExcludes = true) {
    return await _postJson(config.endpoints.stageAll, { project_path: projectPath, mode, apply_excludes: applyExcludes });
}

export async function categorizeFiles(projectPath, paths, categoryName) {
    return await _postJson(config.endpoints.categorize, { project_path: projectPath, paths, category_name: categoryName });
}

export async function terminateProcess(pid) {
    return await _postJson(config.endpoints.terminate, { pid });
}

export async function togglePin(path) {
    return await _postJson(config.endpoints.pin, { path });
}

export async function fetchStats(projectPath, paths) {
    return await _postJson(config.endpoints.stats, { paths, project_path: projectPath });
}

export async function generateContext(params) {
    return await _postJson(config.endpoints.generate, params);
}

export async function collectPaths(params) {
    return await _postJson(config.endpoints.collectPaths, params);
}

export async function openInOs(projectPath, path) {
    await _post(config.endpoints.openPathInOs, { project_path: projectPath, path });
}

export async function toggleFavorite(projectPath, path, action, group) {
    await _post(config.endpoints.favorites, { project_path: projectPath, group_name: group, file_paths: [path], action });
}

export async function manageTag(projectPath, filePath, tag, action) {
    await _post(config.endpoints.manageTag, { project_path: projectPath, file_path: filePath, tag, action });
}

export async function createFile(parentPath, name, isDir = false) {
    return await _postJson(config.endpoints.createFile, { parent_path: parentPath, name, is_dir: isDir });
}
