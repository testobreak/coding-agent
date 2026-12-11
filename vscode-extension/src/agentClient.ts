import * as http from 'http';

export interface EditorContext {
    active_file?: string;
    cursor_line?: number;
    cursor_column?: number;
    selection?: string;
    selection_range?: [[number, number], [number, number]];
    open_tabs: string[];
    diagnostics: any[];
    visible_range?: [number, number];
    unsaved_buffer?: string;
}

export interface EditProposal {
    file_path: string;          // absolute path of the file to change
    proposed_content: string;   // full new file content
    diff: string;               // unified diff, for display/logging
}

/** Final payload of /modify. Files on disk are untouched until the user accepts. */
export interface ModifyResult {
    status: 'success' | 'no_changes' | 'failed';
    message?: string;
    proposals?: EditProposal[];
    file_path?: string | null;  // first proposal (legacy fields)
    patch?: string | null;
    task_id?: string;
}

export class AgentClient {
    private static baseUrl = 'http://localhost:8000';

    private static post(path: string, data: any): Promise<any> {
        return new Promise((resolve, reject) => {
            const payload = JSON.stringify(data);
            const url = new URL(this.baseUrl + path);
            
            const options: http.RequestOptions = {
                hostname: url.hostname,
                port: url.port,
                path: url.pathname,
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Content-Length': Buffer.byteLength(payload)
                }
            };

            const req = http.request(options, (res) => {
                let body = '';
                res.setEncoding('utf8');
                res.on('data', (chunk) => {
                    body += chunk;
                });
                res.on('end', () => {
                    try {
                        const parsed = JSON.parse(body);
                        if (res.statusCode && res.statusCode >= 200 && res.statusCode < 300) {
                            resolve(parsed);
                        } else {
                            reject(new Error(parsed.error || `Request failed with code ${res.statusCode}`));
                        }
                    } catch (e) {
                        reject(new Error(`Failed to parse response: ${e}`));
                    }
                });
            });

            req.on('error', (e) => {
                reject(new Error(`Connection to local agent failed: ${e.message}`));
            });

            req.write(payload);
            req.end();
        });
    }

    private static streamPost(
        path: string,
        data: any,
        onProgress: (data: { type: string; content: any }) => void
    ): Promise<any> {
        return new Promise((resolve, reject) => {
            const payload = JSON.stringify(data);
            const url = new URL(this.baseUrl + path);
            
            const options: http.RequestOptions = {
                hostname: url.hostname,
                port: url.port,
                path: url.pathname,
                method: 'POST',
                headers: {
                    'Content-Type': 'application/json',
                    'Content-Length': Buffer.byteLength(payload)
                }
            };

            const req = http.request(options, (res) => {
                let buffer = '';
                res.setEncoding('utf8');
                res.on('data', (chunk) => {
                    buffer += chunk;
                    const lines = buffer.split('\n\n');
                    buffer = lines.pop() || '';
                    
                    for (const line of lines) {
                        if (line.trim().startsWith('data:')) {
                            const dataText = line.replace(/^\s*data:\s*/, '').trim();
                            if (dataText) {
                                try {
                                    const parsed = JSON.parse(dataText);
                                    if (parsed.type === 'done') {
                                        resolve(parsed.content);
                                    } else if (parsed.type === 'error') {
                                        reject(new Error(parsed.content));
                                    } else {
                                        onProgress(parsed);
                                    }
                                } catch (e) {
                                    console.error('Failed to parse SSE data:', e);
                                }
                            }
                        }
                    }
                });

                res.on('end', () => {
                    if (buffer.trim().startsWith('data:')) {
                        const dataText = buffer.replace(/^\s*data:\s*/, '').trim();
                        if (dataText) {
                            try {
                                const parsed = JSON.parse(dataText);
                                if (parsed.type === 'done') {
                                    resolve(parsed.content);
                                } else if (parsed.type === 'error') {
                                    reject(new Error(parsed.content));
                                } else {
                                    onProgress(parsed);
                                }
                            } catch (e) {
                                // Ignore
                            }
                        }
                    }
                    // Settle the promise if the server closed the stream without a
                    // terminal event (no-op if already resolved/rejected above).
                    reject(new Error(
                        res.statusCode && res.statusCode >= 400
                            ? `Request failed with code ${res.statusCode}`
                            : 'Agent stream ended without a result'
                    ));
                });
            });

            req.on('error', (e) => {
                reject(new Error(`Connection to local agent failed: ${e.message}`));
            });

            req.write(payload);
            req.end();
        });
    }

    public static chat(query: string, context: EditorContext): Promise<any> {
        return this.post('/chat', { query, editor_context: context });
    }

    public static chatStream(query: string, context: EditorContext, onProgress: (data: { type: string; content: any }) => void): Promise<any> {
        return this.streamPost('/chat', { query, editor_context: context }, onProgress);
    }

    public static retrieve(query: string, context: EditorContext): Promise<any> {
        return this.post('/retrieve', { query, editor_context: context });
    }

    public static modify(query: string, context: EditorContext): Promise<any> {
        return this.post('/modify', { query, editor_context: context });
    }

    public static modifyStream(query: string, context: EditorContext, onProgress: (data: { type: string; content: any }) => void): Promise<any> {
        return this.streamPost('/modify', { query, editor_context: context }, onProgress);
    }

    public static applyPatch(filePath: string, patch: string): Promise<any> {
        return this.post('/apply_patch', { file_path: filePath, patch });
    }

    /** Apply `patch` to `content` on the agent without writing anything; resolves to the patched text. */
    public static async previewPatch(content: string, patch: string): Promise<string> {
        const res = await this.post('/preview_patch', { content, patch });
        return res.content;
    }

    public static sendDiagnostics(diagnostics: any[]): Promise<any> {
        return this.post('/diagnostics', { diagnostics });
    }

    public static sendState(state: any): Promise<any> {
        return this.post('/editor/state', state);
    }
}
