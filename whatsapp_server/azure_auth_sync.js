const https = require('https');
const crypto = require('crypto');
const fs = require('fs');
const path = require('path');
const zlib = require('zlib');

function createAzureAuthSync({ account, key, container, blobName = 'baileys_auth/cfe_avisos_session.json.gz', disabled = false }) {
    let debounceTimer = null;
    let isUploading = false;
    let pendingUpload = false;
    let lastUploadHash = null;
    let lastBackupAt = null;
    let lastRestoreAt = null;
    let lastError = null;
    let lastFileCount = 0;
    let lastSizeKb = 0;

    function sleep(ms) {
        return new Promise((resolve) => setTimeout(resolve, ms));
    }

    async function azureRequestWithRetry(method, extraHeaders = {}, payload = null, timeoutMs = 20000, maxAttempts = 3) {
        let lastErr = null;
        for (let attempt = 1; attempt <= maxAttempts; attempt++) {
            try {
                const res = await azureRequest(method, extraHeaders, payload, timeoutMs);
                if (res.statusCode >= 500 && attempt < maxAttempts) {
                    const waitMs = 1500 * attempt;
                    console.warn(`☁️ [AUTH-SYNC] Azure ${method} HTTP ${res.statusCode} (intento ${attempt}/${maxAttempts}); reintentando en ${waitMs}ms...`);
                    await sleep(waitMs);
                    continue;
                }
                return res;
            } catch (err) {
                lastErr = err;
                if (attempt < maxAttempts) {
                    const waitMs = 1500 * attempt;
                    console.warn(`☁️ [AUTH-SYNC] Azure ${method} falló (${err.message}) [intento ${attempt}/${maxAttempts}]; reintentando en ${waitMs}ms...`);
                    await sleep(waitMs);
                }
            }
        }
        throw lastErr || new Error(`Azure ${method} falló tras ${maxAttempts} intentos`);
    }

    function azureRequest(method, extraHeaders = {}, payload = null, timeoutMs = 20000) {
        return new Promise((resolve, reject) => {
            try {
                const nowUtc = new Date().toUTCString();
                const version = '2020-10-02';
                const contentLength = payload ? String(payload.length) : '';
                const headers = {
                    'x-ms-date': nowUtc,
                    'x-ms-version': version,
                    ...extraHeaders
                };
                if (payload) {
                    headers['Content-Length'] = payload.length;
                }

                const canonicalizedHeaders = Object.keys(headers)
                    .filter((k) => k.toLowerCase().startsWith('x-ms-'))
                    .sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()))
                    .map((k) => `${k.toLowerCase()}:${headers[k]}`)
                    .join('\n');

                const contentType = headers['Content-Type'] || '';
                const canonicalizedResource = `/${account}/${container}/${blobName}`;
                const stringToSign = `${method}\n\n\n${contentLength}\n\n${contentType}\n\n\n\n\n\n\n${canonicalizedHeaders}\n${canonicalizedResource}`;

                const decodedKey = Buffer.from(key, 'base64');
                const signature = crypto
                    .createHmac('sha256', decodedKey)
                    .update(stringToSign, 'utf8')
                    .digest('base64');

                headers['Authorization'] = `SharedKey ${account}:${signature}`;

                const req = https.request(
                    {
                        hostname: `${account}.blob.core.windows.net`,
                        path: `/${container}/${blobName}`,
                        method,
                        headers,
                        timeout: timeoutMs
                    },
                    (res) => {
                        const chunks = [];
                        res.on('data', (chunk) => chunks.push(chunk));
                        res.on('end', () => {
                            resolve({
                                statusCode: res.statusCode,
                                body: Buffer.concat(chunks)
                            });
                        });
                    }
                );

                req.on('timeout', () => {
                    req.destroy(new Error(`Timeout (${timeoutMs}ms) en Azure ${method}`));
                });
                req.on('error', reject);

                if (payload) req.write(payload);
                req.end();
            } catch (err) {
                reject(err);
            }
        });
    }

    function cancelPendingBackup() {
        if (debounceTimer) {
            clearTimeout(debounceTimer);
            debounceTimer = null;
        }
        pendingUpload = false;
    }

    function isValidRegisteredCreds(credsPath) {
        try {
            if (!fs.existsSync(credsPath)) return false;
            const parsed = JSON.parse(fs.readFileSync(credsPath, 'utf8'));
            return Boolean(parsed && (parsed.registered === true || (parsed.me && parsed.me.id)));
        } catch (e) {
            return false;
        }
    }

    async function restoreAuthFromAzure(authFolder) {
        if (disabled) return false;
        const credsPath = path.join(authFolder, 'creds.json');
        if (isValidRegisteredCreds(credsPath)) {
            return false;
        }

        try {
            const res = await azureRequestWithRetry('GET');
            if (res.statusCode === 404) {
                console.log('☁️ [AUTH-SYNC] No existe sesión previa en Azure Blob; se requerirá escanear QR.');
                return false;
            }
            if (res.statusCode !== 200) {
                lastError = `GET HTTP ${res.statusCode}`;
                console.error(`☁️ [AUTH-SYNC] Error HTTP ${res.statusCode} al descargar sesión de Azure.`);
                return false;
            }

            const rawJson = zlib.gunzipSync(res.body).toString('utf8');
            const snapshot = JSON.parse(rawJson);
            if (!snapshot || !snapshot.files || !snapshot.files['creds.json']) {
                lastError = 'Snapshot inválido o sin creds.json';
                console.warn('☁️ [AUTH-SYNC] Snapshot en Azure inválido o sin creds.json.');
                return false;
            }

            fs.mkdirSync(authFolder, { recursive: true });
            let count = 0;
            for (const [filename, content] of Object.entries(snapshot.files)) {
                const safeName = path.basename(filename);
                if (!safeName || safeName !== filename) continue;
                fs.writeFileSync(path.join(authFolder, safeName), content, 'utf8');
                count++;
            }

            lastUploadHash = crypto.createHash('sha256').update(JSON.stringify(snapshot.files)).digest('hex');
            lastRestoreAt = new Date().toISOString();
            lastFileCount = count;
            lastSizeKb = Number((res.body.length / 1024).toFixed(1));
            lastError = null;
            console.log(`☁️ [AUTH-SYNC] Sesión de WhatsApp restaurada desde Azure (${count} archivos, actualizada: ${snapshot.updatedAt || 'N/A'}).`);
            return true;
        } catch (err) {
            lastError = err.message;
            console.error('☁️ [AUTH-SYNC] Error al restaurar sesión desde Azure:', err.message);
            return false;
        }
    }

    async function backupAuthToAzure(authFolder, reason = 'update') {
        if (disabled) return false;

        const credsPath = path.join(authFolder, 'creds.json');
        if (!isValidRegisteredCreds(credsPath)) {
            return false;
        }

        if (isUploading) {
            pendingUpload = true;
            return false;
        }

        isUploading = true;
        try {
            const entries = fs.readdirSync(authFolder, { withFileTypes: true });
            const files = {};
            for (const entry of entries) {
                if (!entry.isFile() || !entry.name.endsWith('.json')) continue;
                try {
                    files[entry.name] = fs.readFileSync(path.join(authFolder, entry.name), 'utf8');
                } catch (readErr) {
                    // Archivo en rotación durante la lectura; se omite en este ciclo
                }
            }

            if (!files['creds.json']) {
                return false;
            }

            const payloadObj = {
                version: 1,
                updatedAt: new Date().toISOString(),
                files
            };
            const hashInput = JSON.stringify(files);
            const currentHash = crypto.createHash('sha256').update(hashInput).digest('hex');
            if (currentHash === lastUploadHash) {
                return true;
            }

            const gzipped = zlib.gzipSync(Buffer.from(JSON.stringify(payloadObj), 'utf8'), { level: 6 });
            const res = await azureRequestWithRetry(
                'PUT',
                {
                    'x-ms-blob-type': 'BlockBlob',
                    'Content-Type': 'application/gzip'
                },
                gzipped
            );

            if (res.statusCode === 201 || res.statusCode === 200) {
                lastUploadHash = currentHash;
                lastBackupAt = payloadObj.updatedAt;
                lastFileCount = Object.keys(files).length;
                lastSizeKb = Number((gzipped.length / 1024).toFixed(1));
                lastError = null;
                console.log(`☁️ [AUTH-SYNC] Sesión respaldada en Azure (${lastFileCount} archivos, ${lastSizeKb.toFixed(1)} KB) [${reason}].`);
                return true;
            }

            lastError = `PUT HTTP ${res.statusCode}`;
            console.error(`☁️ [AUTH-SYNC] Error HTTP ${res.statusCode} al respaldar sesión en Azure.`);
            return false;
        } catch (err) {
            lastError = err.message;
            console.error('☁️ [AUTH-SYNC] Error al respaldar sesión en Azure:', err.message);
            return false;
        } finally {
            isUploading = false;
            if (pendingUpload) {
                pendingUpload = false;
                scheduleAuthBackup(authFolder, 'queued', 3000);
            }
        }
    }

    function scheduleAuthBackup(authFolder, reason = 'update', delayMs = 5000) {
        if (disabled) return;
        if (debounceTimer) clearTimeout(debounceTimer);
        debounceTimer = setTimeout(() => {
            debounceTimer = null;
            backupAuthToAzure(authFolder, reason);
        }, delayMs);
    }

    async function flushAuthBackup(authFolder, reason = 'shutdown') {
        cancelPendingBackup();
        await backupAuthToAzure(authFolder, reason);
    }

    async function deleteAuthFromAzure() {
        cancelPendingBackup();
        lastUploadHash = null;
        if (disabled) return false;
        try {
            const res = await azureRequest('DELETE');
            if (res.statusCode === 202 || res.statusCode === 200 || res.statusCode === 404) {
                console.log('☁️ [AUTH-SYNC] Sesión remota eliminada de Azure Blob.');
                return true;
            }
            console.error(`☁️ [AUTH-SYNC] Error HTTP ${res.statusCode} al eliminar sesión de Azure.`);
            return false;
        } catch (err) {
            console.error('☁️ [AUTH-SYNC] Error al eliminar sesión de Azure:', err.message);
            return false;
        }
    }

    function getStatus() {
        return {
            enabled: !disabled,
            account,
            container,
            blobName,
            lastBackupAt,
            lastRestoreAt,
            lastFileCount,
            lastSizeKb,
            lastError
        };
    }

    return {
        restoreAuthFromAzure,
        backupAuthToAzure,
        scheduleAuthBackup,
        flushAuthBackup,
        deleteAuthFromAzure,
        cancelPendingBackup,
        getStatus
    };
}

module.exports = { createAzureAuthSync };
