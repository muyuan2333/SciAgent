/**
 * SciLoop API 客户端 —— 严格对齐后端冻结契约：
 *   POST /v1/auth/dev-login            -> {token, tenant_id, user_id, roles, expires_in}
 *   POST /v1/auth/dev-login / GET me
 *   POST /v1/runs                      -> {run_id, status, created_at}
 *   GET  /v1/runs/{id}/state
 *   POST /v1/runs/{id}/sse-ticket      -> {ticket, expires_in}
 *   GET  /v1/runs/{id}/events?last_event_id=  (SSE，Bearer 鉴权 + 断点续推；
 *        历史回放也走同一 Bearer，不使用 ?ticket=)
 *   GET  /v1/runs/{id}/events/history?after_event_id=
 *   POST /v1/runs/{id}/approve         {decision: approve|reject|edit, request_id, reason, patch}
 *
 * 同源部署（FastAPI 直接托管本前端），默认 baseUrl 为空字符串。
 */

export const API_BASE_URL: string =
  (process.env.REACT_APP_API_URL as string | undefined)?.replace(/\/+$/, '') ?? '';

const TOKEN_KEY = 'sciagent.token';
const SESSION_KEY = 'sciagent.session';

export interface Session {
  token: string;
  tenant_id: string;
  user_id: string;
  roles: string[];
  expires_at: number;
}

export class ApiError extends Error {
  code: string;
  status: number;
  traceId?: string;

  constructor(message: string, code: string, status: number, traceId?: string) {
    super(message);
    this.name = 'ApiError';
    this.code = code;
    this.status = status;
    this.traceId = traceId;
  }
}

type Json = Record<string, any>;

/** 工作空间：按研究课题隔离 run / 文件 / 记忆。
 *  `workspace_id === ''` 是默认空间（虚拟空间，不可改名/删除）。 */
export interface Workspace {
  workspace_id: string;
  name: string;
  description: string;
  created_by: string;
  created_at: string;
  updated_at: string;
  archived: boolean;
  runs: number;
  files: number;
  /** 绑定的根目录；空串表示不限制（默认空间即如此） */
  root_dir?: string;
}

/** 默认空间的 id 哨兵：后端约定空串 */
export const DEFAULT_WORKSPACE_ID = '';

function readSession(): Session | null {
  try {
    const raw = localStorage.getItem(SESSION_KEY);
    if (!raw) return null;
    const s = JSON.parse(raw) as Session;
    if (!s.token || !s.expires_at) return null;
    if (s.expires_at * 1000 < Date.now() + 30_000) return null;
    return s;
  } catch {
    return null;
  }
}

function writeSession(s: Session | null): void {
  if (s) {
    localStorage.setItem(SESSION_KEY, JSON.stringify(s));
    localStorage.setItem(TOKEN_KEY, s.token);
  } else {
    localStorage.removeItem(SESSION_KEY);
    localStorage.removeItem(TOKEN_KEY);
  }
}

export function currentSession(): Session | null {
  return readSession();
}

/**
 * 强制换一枚新令牌（并发共享同一次登录，避免一次 401 打出 N 次 dev-login）。
 *
 * 本地 `expires_at` 只说明「本地看着没过期」，服务端可能因为换过签名密钥、
 * 换过数据目录、时钟偏差而一口回 401。以前这里没有任何自愈：死 token 会被
 * 反复重发，界面就一直停在「加载失败：登录凭证无效或已过期」，点「重试」也没用。
 */
let reauthPromise: Promise<Session> | null = null;

async function refreshSession(): Promise<Session> {
  if (!reauthPromise) {
    reauthPromise = api.login().finally(() => {
      reauthPromise = null;
    });
  }
  return reauthPromise;
}

async function send(
  path: string,
  options: { method?: string; body?: unknown; signal?: AbortSignal } = {},
  token?: string | null
): Promise<Response> {
  const { method = 'GET', body, signal } = options;
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  if (token) headers.Authorization = `Bearer ${token}`;

  try {
    return await fetch(`${API_BASE_URL}${path}`, {
      method,
      headers,
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
  } catch (e: any) {
    if (e?.name === 'AbortError') throw e;
    throw new ApiError('无法连接服务，请确认后端已启动', 'NETWORK', 0);
  }
}

async function parseResponse<T>(res: Response): Promise<T> {
  const text = await res.text();
  let payload: any = null;
  if (text) {
    try {
      payload = JSON.parse(text);
    } catch {
      payload = null;
    }
  }

  if (!res.ok) {
    const errBody = payload && payload.error ? payload.error : null;
    throw new ApiError(
      errBody?.message || payload?.detail || `请求失败（HTTP ${res.status}）`,
      errBody?.code || `HTTP_${res.status}`,
      res.status,
      errBody?.trace_id
    );
  }
  return (payload ?? ({} as T)) as T;
}

async function request<T = Json>(
  path: string,
  options: { method?: string; body?: unknown; auth?: boolean; signal?: AbortSignal } = {}
): Promise<T> {
  const { auth = true, ...rest } = options;
  if (!auth) {
    return parseResponse<T>(await send(path, rest));
  }

  let session = readSession();
  if (!session) session = await refreshSession();

  let res = await send(path, rest, session.token);
  if (res.status === 401) {
    // 令牌失效（服务端换密钥/过期）：换新的再来一次，别把死凭证一直甩给用户
    const fresh = await refreshSession();
    res = await send(path, rest, fresh.token);
  }
  return parseResponse<T>(res);
}

/** 需要 Bearer 的原生 fetch（上传/下载）：同样带一次 401 自愈。 */
async function authFetch(url: string, init: RequestInit = {}): Promise<Response> {
  let session = readSession();
  if (!session) session = await refreshSession();

  const call = (token: string) =>
    fetch(url, {
      ...init,
      headers: { ...((init.headers as Record<string, string>) || {}), Authorization: `Bearer ${token}` },
    });

  const res = await call(session.token);
  if (res.status !== 401) return res;
  const fresh = await refreshSession();
  return call(fresh.token);
}

export const api = {
  baseUrl: API_BASE_URL,

  session: currentSession,

  async login(tenantId = 'ui-tenant', userId = 'ui-user'): Promise<Session> {
    const r = await request<{
      token: string;
      tenant_id: string;
      user_id: string;
      roles: string[];
      expires_in: number;
    }>('/v1/auth/dev-login', {
      method: 'POST',
      auth: false,
      body: { tenant_id: tenantId, user_id: userId },
    });
    const session: Session = {
      token: r.token,
      tenant_id: r.tenant_id,
      user_id: r.user_id,
      roles: r.roles ?? [],
      expires_at: Math.floor(Date.now() / 1000) + (r.expires_in ?? 3600),
    };
    writeSession(session);
    return session;
  },

  logout(): void {
    writeSession(null);
  },

  async ensureSession(force = false): Promise<Session> {
    if (force) return refreshSession();
    const existing = readSession();
    if (!existing) return refreshSession();
    try {
      // 本地没过期 ≠ 服务端认可（换密钥/换数据目录都会让旧票据作废），探一次再决定
      await request('/v1/auth/me');
      return readSession() ?? existing;
    } catch (e: any) {
      if (e instanceof ApiError && e.status === 401) return refreshSession();
      return existing; // 网络不通时保留登录态，别把人踢回未登录
    }
  },

  /** 强制换新令牌（SSE 等不走 request() 的通道用）。 */
  refreshSession,

  /** 供调试/诊断：当前令牌是否被服务端认可。 */
  async checkSession(): Promise<boolean> {
    try {
      await request('/v1/auth/me');
      return true;
    } catch {
      return false;
    }
  },

  async me(): Promise<{ tenant_id: string; user_id: string; roles: string[] }> {
    return request('/v1/auth/me');
  },

  /** 对已完成的 run 追问：复用该 run 的证据池，不重新检索、不推进 DAG。 */
  async askFollowup(
    runId: string,
    question: string,
    timeoutMs = 180_000
  ): Promise<{
    turn: number;
    question: string;
    answer: string;
    answered: boolean;
    citations: Json[];
    model: string;
    context_basis?: Json;
    artifacts?: string[];
  }> {
    // 追问可能要走模型（长文改写要几十秒到几分钟）。这里给一个上限：
    // 没有超时的话，一旦后端卡住，界面会永远停在「追问中…」且输入框不可用，
    // 只能刷新页面——用户已经踩过这个坑。
    // 注意：前端 abort 不会取消后端任务，后端仍会落库，刷新后能看到结果。
    const ctrl = typeof AbortController !== 'undefined' ? new AbortController() : null;
    const timer = ctrl ? setTimeout(() => ctrl.abort(), timeoutMs) : null;
    try {
      return await request(`/v1/runs/${encodeURIComponent(runId)}/followup`, {
        method: 'POST',
        body: { question },
        signal: ctrl?.signal,
      });
    } catch (e: any) {
      if (e?.name === 'AbortError') {
        throw new Error(
          `追问超过 ${Math.round(timeoutMs / 1000)} 秒仍未返回（模型可能较慢）。` +
            '后端通常仍在继续，稍后刷新页面可在「本轮产物」与对话里看到结果。'
        );
      }
      throw e;
    } finally {
      if (timer) clearTimeout(timer);
    }
  },

  async listFollowups(runId: string): Promise<{
    followups: Array<{
      turn: number;
      question: string;
      answer: string;
      citations: Json[];
      model: string;
      created_at: string;
    }>;
    total: number;
  }> {
    return request(`/v1/runs/${encodeURIComponent(runId)}/followups`);
  },

  async createRun(goal: string, extra: Json = {}): Promise<{
    run_id: string;
    status: string;
    created_at: string;
    workspace_id?: string;
  }> {
    return request('/v1/runs', { method: 'POST', body: { goal, ...extra } });
  },

  /**
   * 列出运行记录
   * GET /v1/runs?workspace_id=&limit=
   * workspaceId 不传 = 不过滤（后端兼容语义）；传空串 = 只看默认空间。
   */
  async listRuns(
    workspaceId?: string,
    limit = 50
  ): Promise<{
    items: Array<{
      run_id: string; goal: string; status: string; stage: string;
      created_at: string; updated_at: string; workspace_id: string;
    }>;
    total: number;
  }> {
    const qs = new URLSearchParams({ limit: String(limit) });
    if (workspaceId !== undefined) qs.set('workspace_id', workspaceId);
    return request(`/v1/runs?${qs.toString()}`);
  },

  // ---------------------------------------------------------------- 工作空间
  async listWorkspaces(includeArchived = false): Promise<{
    items: Workspace[];
    total: number;
  }> {
    return request(`/v1/workspaces?include_archived=${includeArchived ? 'true' : 'false'}`);
  },

  async createWorkspace(
    name: string,
    description = '',
    rootDir = ''
  ): Promise<Workspace> {
    return request('/v1/workspaces', {
      method: 'POST',
      body: { name, description, root_dir: rootDir },
    });
  },

  async updateWorkspace(
    workspaceId: string,
    patch: { name?: string; description?: string; archived?: boolean; root_dir?: string }
  ): Promise<Workspace> {
    return request(`/v1/workspaces/${encodeURIComponent(workspaceId)}`, {
      method: 'PATCH',
      body: patch,
    });
  },

  async deleteWorkspace(
    workspaceId: string,
    force = false
  ): Promise<{ workspace_id: string; deleted: boolean; migrated: Json }> {
    return request(
      `/v1/workspaces/${encodeURIComponent(workspaceId)}?force=${force ? 'true' : 'false'}`,
      { method: 'DELETE' }
    );
  },

  async getState(runId: string): Promise<Json> {
    return request(`/v1/runs/${encodeURIComponent(runId)}/state`);
  },

  async sseTicket(runId: string, ttlSeconds = 900): Promise<string> {
    const r = await request<{ ticket: string }>(
      `/v1/runs/${encodeURIComponent(runId)}/sse-ticket`,
      { method: 'POST', body: { ttl_seconds: ttlSeconds } }
    );
    return r.ticket;
  },

  async history(
    runId: string,
    afterEventId = 0,
    limit = 500
  ): Promise<{ items?: any[]; next_cursor?: string; truncated?: boolean; [k: string]: any }> {
    return request(
      `/v1/runs/${encodeURIComponent(runId)}/events/history` +
        `?after_event_id=${afterEventId}&limit=${limit}`
    );
  },

  async approve(
    runId: string,
    payload: { decision: 'approve' | 'reject' | 'edit'; request_id: string; reason?: string; patch?: Json }
  ): Promise<Json> {
    return request(`/v1/runs/${encodeURIComponent(runId)}/approve`, {
      method: 'POST',
      body: payload,
    });
  },

  /**
   * 请求停止运行。后端是协作式取消：DB 状态置 cancelled，执行器在节点边界
   * 自查后停止后续任务；已终态的 run 调用是幂等的（返回当前状态，不覆盖）。
   */
  async cancelRun(
    runId: string,
    reason = ''
  ): Promise<{ run_id: string; status: string; cancelled: boolean;
              already_terminal: boolean; previous_status: string; note: string }> {
    return request(`/v1/runs/${encodeURIComponent(runId)}/cancel`, {
      method: 'POST',
      body: { reason },
    });
  },

  /** 列出某次运行的产物（右侧栏「本轮产物」）。只返回元数据，内容走下载接口。 */
  async listRunArtifacts(runId: string): Promise<{
    run_id: string;
    items: Array<{ name: string; size_bytes: number; created_at: string; kind: string }>;
    total: number;
  }> {
    return request(`/v1/runs/${encodeURIComponent(runId)}/artifacts`);
  },

  /** 把本轮正文导出为 Word（写入工作空间目录或数据目录，并登记为产物）。 */
  async exportRunDocx(
    runId: string,
    fileName = ''
  ): Promise<{ artifact: string; path: string; size_bytes: number }> {
    return request(`/v1/runs/${encodeURIComponent(runId)}/export`, {
      method: 'POST',
      body: { format: 'docx', file_name: fileName },
    });
  },

  artifactUrl(runId: string, name: string): string {
    return `${API_BASE_URL}/v1/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(name)}`;
  },

  /** 在系统文件管理器中定位产物（桌面端「打开所在文件夹」）。 */
  async revealArtifact(
    runId: string,
    name: string
  ): Promise<{ revealed?: boolean; path?: string }> {
    return request(
      `/v1/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(name)}/reveal`,
      { method: 'POST', body: {} }
    );
  },

  /** 产物下载需要 Bearer，`<a href>` 带不上头，这里取回 blob 再由前端存盘。 */
  async downloadArtifact(runId: string, name: string): Promise<Blob> {
    const res = await authFetch(api.artifactUrl(runId, name));
    if (!res.ok) {
      let message = `下载失败（HTTP ${res.status}）`;
      try {
        const body = await res.json();
        message = body?.error?.message ?? message;
      } catch {
        /* 非 JSON 响应 */
      }
      throw new ApiError(message, `HTTP_${res.status}`, res.status);
    }
    return res.blob();
  },

  // ---------------- 模型配置 ----------------
  async getSettings(): Promise<{
    llm: {
      base_url: string;
      model: string;
      api_key_masked: string;
      temperature: number;
      timeout_seconds: number;
      configured: boolean;
      /** 当前生效来源：config=本地设置 / env=内置配置 / mixed=配置不完整 / none */
      source?: string;
      source_label?: string;
    };
    config_path: string;
  }> {
    return request('/v1/settings');
  },

  async saveSettings(llm: {
    base_url?: string;
    model?: string;
    api_key?: string;
    temperature?: number;
    timeout_seconds?: number;
  }): Promise<any> {
    return request('/v1/settings', { method: 'PUT', body: { llm } });
  },

  async testLlm(): Promise<{
    ok: boolean;
    model: string;
    latency_ms: number;
    reply: string;
    error: string;
  }> {
    return request('/v1/settings/llm/test', { method: 'POST', body: {} });
  },

  /**
   * 后端健康信息（公开端点，不需要 token）。
   * `executor_mode` 决定页面上显示「A9 编排引擎」还是「演示执行器」——
   * 前端不再硬编码执行器身份，避免后端已切 A9 而 UI 还在自我贬低。
   */
  async health(): Promise<{ status: string; executor_mode: string; version: string }> {
    const res = await fetch(`${API_BASE_URL}/healthz`);
    if (!res.ok) throw new ApiError(`healthz 返回 ${res.status}`, 'HEALTH_FAILED', res.status);
    const data: Json = await res.json();
    return {
      status: data?.status ?? 'unknown',
      executor_mode: data?.checks?.executor?.mode ?? 'none',
      version: data?.checks?.version ?? '—',
    };
  },

  // ---------------- 文件管理 ----------------
  /**
   * 上传文件
   * POST /v1/files/upload
   */
  async uploadFile(
    file: File,
    workspaceId?: string
  ): Promise<{ file_id: string; filename: string; size: number; mime_type: string; created_at: string; workspace_id?: string }> {
    const formData = new FormData();
    formData.append('file', file);
    if (workspaceId !== undefined) formData.append('workspace_id', workspaceId);

    const res = await authFetch(`${API_BASE_URL}/v1/files/upload`, {
      method: 'POST',
      body: formData,
    });

    if (!res.ok) {
      let message = `上传失败（HTTP ${res.status}）`;
      try {
        const body = await res.json();
        message = body?.error?.message ?? message;
      } catch {
        /* 非 JSON 响应 */
      }
      throw new ApiError(message, `HTTP_${res.status}`, res.status);
    }

    return res.json();
  },

  /**
   * 列出当前租户下的文件
   * GET /v1/files?page=1&per_page=50
   */
  async listFiles(page: number = 1, perPage: number = 50, workspaceId?: string): Promise<{ files: any[]; total: number; page: number; per_page: number }> {
    const qs = new URLSearchParams({ page: String(page), per_page: String(perPage) });
    if (workspaceId !== undefined) qs.set('workspace_id', workspaceId);
    return request(`/v1/files?${qs.toString()}`);
  },

  /**
   * 获取文件信息
   * GET /v1/files/{file_id}
   */
  async getFile(fileId: string): Promise<any> {
    return request(`/v1/files/${encodeURIComponent(fileId)}`);
  },

  /**
   * 下载文件内容（返回二进制流）
   * GET /v1/files/{file_id}/content
   */
  async downloadFileContent(fileId: string): Promise<Blob> {
    const res = await authFetch(`${API_BASE_URL}/v1/files/${encodeURIComponent(fileId)}/content`);

    if (!res.ok) {
      let message = `下载失败（HTTP ${res.status}）`;
      try {
        const body = await res.json();
        message = body?.error?.message ?? message;
      } catch {
        /* 非 JSON 响应 */
      }
      throw new ApiError(message, `HTTP_${res.status}`, res.status);
    }

    // 目前是 hex 编码，实际应该改为流式传输
    const binaryData = await res.json();
    const hex = binaryData.content;
    const bytes = new Uint8Array(hex.length / 2);
    for (let i = 0; i < hex.length; i += 2) {
      bytes[i / 2] = parseInt(hex.substr(i, 2), 16);
    }
    return new Blob([bytes]);
  },

  /**
   * 删除文件
   * DELETE /v1/files/{file_id}
   */
  async deleteFile(fileId: string): Promise<{ deleted: boolean }> {
    return request(`/v1/files/${encodeURIComponent(fileId)}`, { method: 'DELETE' });
  },

  /** 文件二进制地址（可用于 <img src> 预览，需要带 Bearer 时改用 fetchFileBlob）。 */
  fileRawUrl(fileId: string): string {
    return `${API_BASE_URL}/v1/files/${encodeURIComponent(fileId)}/raw`;
  },

  /** 取回文件二进制（预览/下载用，走鉴权）。 */
  async fetchFileBlob(fileId: string): Promise<Blob> {
    const res = await authFetch(api.fileRawUrl(fileId));
    if (!res.ok) {
      throw new ApiError(`读取文件失败（HTTP ${res.status}）`, `HTTP_${res.status}`, res.status);
    }
    return res.blob();
  },

  /** 用系统默认程序打开文件（桌面端双击的等价操作）。 */
  async openFile(fileId: string): Promise<{ opened: boolean; path?: string }> {
    return request(`/v1/files/${encodeURIComponent(fileId)}/open`, { method: 'POST', body: {} });
  },

  /** 在资源管理器中定位文件。 */
  async revealFile(fileId: string): Promise<{ revealed: boolean; path?: string }> {
    return request(`/v1/files/${encodeURIComponent(fileId)}/reveal`, { method: 'POST', body: {} });
  },

  // ---------------- 多 Agent 并行委派 ----------------
  /** 把 N 个目标同时派给 N 个 Agent，等全部到终态后汇总。 */
  async fanout(targets: Array<{
    plugin_id: string;
    tool?: string;
    params?: Record<string, any>;
    label?: string;
  }>, opts?: { maxConcurrency?: number; timeoutSeconds?: number; runId?: string }): Promise<{
    ok: boolean;
    summary: {
      total: number; succeeded: number; failed: number;
      concurrency: number; elapsed_ms: number; serial_baseline_ms: number;
      conflict_count: number; consensus: string;
    };
    results: Array<{
      label: string; plugin_id: string; tool: string; ok: boolean;
      state?: string; elapsed_ms: number; chars: number; text: string;
      error?: string; message?: string; task_id?: string; confidence?: number;
    }>;
    joined_text: string;
    /** 多路结论分歧：一律 unresolved，后端不会替用户挑一个当答案。 */
    conflicts: Array<{
      conflict_id: string;
      claim_key: string;
      kind: 'polarity' | 'numeric';
      summary: string;
      positions: Array<{
        label: string; plugin_id: string; key: string; text: string;
        polarity: number; numbers: number[]; explicit: boolean; confidence: number;
      }>;
      resolution: string;
      hint: string;
    }>;
    consensus: {
      status: 'conflict' | 'aligned' | 'insufficient';
      comparable: number;
      note: string;
    };
  }> {
    return request('/v1/agents/fanout', {
      method: 'POST',
      body: {
        targets,
        max_concurrency: opts?.maxConcurrency ?? 4,
        timeout_seconds: opts?.timeoutSeconds ?? 120,
        run_id: opts?.runId,
      },
    });
  },

  // ---------------- 插件（能力扩展） ----------------
  async listPlugins(): Promise<any> {
    return request('/v1/plugins');
  },

  /** 探测一个 MCP server（stdio 会真实启动子进程；HTTP 会发起一次握手），需 admin。 */
  async probeMcp(target: { command?: string; args?: string[]; url?: string }): Promise<{
    ok: boolean;
    server?: { name?: string; version?: string };
    protocol_version?: string;
    tools?: Array<{ name: string; description?: string; input_schema?: any }>;
    error?: string;
  }> {
    return request('/v1/plugins/mcp/probe', { method: 'POST', body: target });
  },

  /** 预置 MCP 模板 + 常用目录。 */
  async getMcpPresets(): Promise<{
    presets: Array<{
      id: string; name: string; description: string; transport: string;
      params: Array<{ name: string; label: string; kind?: string; required?: boolean;
                      placeholder?: string; help?: string }>;
      tools_hint?: string[]; risk_level?: string;
    }>;
    env_dirs: Record<string, string>;
  }> {
    return request('/v1/plugins/mcp/presets');
  },

  /** 按模板一键接入（后端探测 + 注册）。 */
  async installMcpPreset(presetId: string, params: Record<string, string>, tools?: string[]): Promise<{
    ok: boolean; plugin_id: string; tools: string[]; server?: any;
  }> {
    return request('/v1/plugins/mcp/install', {
      method: 'POST',
      body: { preset_id: presetId, params, ...(tools ? { tools } : {}) },
    });
  },

  /** 粘贴 mcpServers 配置批量导入。 */
  async importMcpConfig(config: string): Promise<{
    results: Array<{ name: string; ok: boolean; plugin_id?: string; tools?: string[]; error?: string }>;
    registered: number; total: number;
  }> {
    return request('/v1/plugins/mcp/import', { method: 'POST', body: { config } });
  },

  // ---------------- A2A（把目标委派给别的 Agent） ----------------
  /** 拉远端 AgentCard，看它声明了哪些 skill。 */
  async probeA2A(target: { url: string; bearer?: string }): Promise<{
    ok: boolean;
    agent?: { name?: string; description?: string; version?: string; url?: string };
    protocol_version?: string;
    tools?: Array<{ name: string; description?: string; input_schema?: any }>;
    error?: string;
  }> {
    return request('/v1/plugins/a2a/probe', { method: 'POST', body: target });
  },

  /** 探测 + 一步注册成 a2a 插件。 */
  async connectA2A(target: {
    url: string;
    bearer?: string;
    skills?: string[];
    name?: string;
    plugin_id?: string;
    task_timeout?: number;
  }): Promise<{
    plugin_id: string;
    name: string;
    entry_type: string;
    tools: string[];
    agent?: { name?: string; version?: string };
    protocol_version?: string;
  }> {
    return request('/v1/plugins/a2a/connect', { method: 'POST', body: target });
  },

  /** 注册插件清单（MCP 类型同样走这里）。 */
  async registerPlugin(manifest: any): Promise<any> {
    return request('/v1/plugins/manifests', { method: 'POST', body: manifest });
  },

  /** 调用插件工具。 */
  async invokePlugin(
    pluginId: string,
    tool: string,
    params: Record<string, any> = {}
  ): Promise<any> {
    return request(`/v1/plugins/${encodeURIComponent(pluginId)}/invoke`, {
      method: 'POST',
      body: { tool, params },
    });
  },

  async unregisterPlugin(pluginId: string): Promise<{ unregistered: boolean }> {
    return request(`/v1/plugins/${encodeURIComponent(pluginId)}`, { method: 'DELETE' });
  },

  /** MCP 服务端暴露的资源清单。supported=false 表示该 server 没声明 resources 能力。 */
  async listMcpResources(pluginId: string): Promise<{
    ok: boolean; supported?: boolean; count?: number;
    resources: Array<{ uri: string; name?: string; description?: string; mime_type?: string }>;
    message?: string;
  }> {
    return request(`/v1/plugins/${encodeURIComponent(pluginId)}/mcp/resources`);
  },

  /** 读一个资源（纯文本）。需要 admin，资源 URI 不受工具白名单约束。 */
  async readMcpResource(
    pluginId: string,
    uri: string
  ): Promise<{ ok: boolean; uri?: string; text?: string; chars?: number; message?: string }> {
    return request(`/v1/plugins/${encodeURIComponent(pluginId)}/mcp/resources/read`, {
      method: 'POST',
      body: { uri },
    });
  },

  async listMcpPrompts(pluginId: string): Promise<{
    ok: boolean; supported?: boolean;
    prompts: Array<{ name: string; description?: string; arguments?: any[] }>;
    message?: string;
  }> {
    return request(`/v1/plugins/${encodeURIComponent(pluginId)}/mcp/prompts`);
  },

  async getMcpPrompt(
    pluginId: string,
    name: string,
    args: Record<string, any> = {}
  ): Promise<{ ok: boolean; name?: string; text?: string; message?: string }> {
    return request(`/v1/plugins/${encodeURIComponent(pluginId)}/mcp/prompts/get`, {
      method: 'POST',
      body: { name, arguments: args },
    });
  },

  // ---------------- 沙箱（远程执行环境） ----------------
  /** 云端沙箱的配置与可达性。configured=false 时后端不会发任何请求。 */
  async sandboxStatus(): Promise<{
    configured: boolean; reachable: boolean; mode?: string;
    url_host?: string; has_token?: boolean; detail?: string;
  }> {
    return request('/v1/tools/sandbox/status');
  },

  /** 在远程沙箱执行代码（需 admin）。未配置时返回 ok=false + NOT_CONFIGURED。 */
  async sandboxExecute(
    code: string,
    language = 'python',
    timeout?: number
  ): Promise<{ ok: boolean; stdout?: string; stderr?: string; exit_code?: number;
              error?: string; detail?: string }> {
    return request('/v1/tools/sandbox/execute', {
      method: 'POST',
      body: { code, language, ...(timeout ? { timeout } : {}) },
    });
  },

  // ---------------- 角色间消息 ----------------
  async listAgentRoles(): Promise<{ roles: any[]; total: number }> {
    return request('/v1/agents/roles');
  },

  async sendAgentMessage(payload: {
    run_id: string; from_role: string; to_role: string;
    content: string; kind?: string; await_reply?: boolean;
  }): Promise<any> {
    return request('/v1/agents/messages', { method: 'POST', body: payload });
  },

  async listAgentMessages(runId: string, limit = 200): Promise<{ messages: any[] }> {
    return request(
      `/v1/agents/messages?run_id=${encodeURIComponent(runId)}&limit=${limit}`
    );
  },

  // ---------------- 技能（可复用任务模板） ----------------
  async listSkills(category?: string): Promise<{ skills: any[]; total: number }> {
    const q = category ? `?category=${encodeURIComponent(category)}` : '';
    return request(`/v1/skills${q}`);
  },

  async createSkill(payload: {
    name: string;
    prompt: string;
    category: 'literature' | 'office' | 'code';
    description?: string;
    params?: Array<{ name: string; label?: string; placeholder?: string; required?: boolean; default?: string }>;
  }): Promise<any> {
    return request('/v1/skills', { method: 'POST', body: payload });
  },

  async deleteSkill(skillId: string): Promise<{ deleted: boolean }> {
    return request(`/v1/skills/${encodeURIComponent(skillId)}`, { method: 'DELETE' });
  },

  /** 填参数 → 服务端渲染提示词并直接创建 run。 */
  async runSkill(
    skillId: string,
    params: Record<string, string>,
    fileIds: string[] = []
  ): Promise<{ run_id: string; goal: string; category: string; skill_id: string; status?: string; created_at?: string }> {
    return request(`/v1/skills/${encodeURIComponent(skillId)}/run`, {
      method: 'POST',
      body: { params, file_ids: fileIds },
    });
  },
};

export default api;
