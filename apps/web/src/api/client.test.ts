/**
 * 回归锁定：令牌被服务端作废时，客户端必须自愈（重新 dev-login 并重试一次）。
 *
 * 背景：`.env` 里写过 SCILOOP_TOKEN_SECRET，导致服务端改用公开常量验签；
 * 换版本后浏览器里用旧密钥签发的 token 全部 401，而客户端只会把死 token
 * 反复重发 —— 界面永久停在「加载失败：登录凭证无效或已过期」+「检测中…」。
 */
import { api, ApiError } from './client';

const SESSION_KEY = 'sciagent.session';

function fakeResponse(status: number, body?: unknown) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => (body === undefined ? '' : JSON.stringify(body)),
    json: async () => body,
  } as unknown as Response;
}

const unauthorized = () =>
  fakeResponse(401, { error: { code: 'UNAUTHORIZED', message: '登录凭证无效或已过期' } });

function seedSession(token = 'stale-token') {
  localStorage.setItem(
    SESSION_KEY,
    JSON.stringify({
      token,
      tenant_id: 'ui-tenant',
      user_id: 'ui-user',
      roles: ['user'],
      expires_at: Math.floor(Date.now() / 1000) + 3600,
    })
  );
}

describe('api 客户端鉴权自愈', () => {
  let fetchMock: jest.Mock;

  beforeEach(() => {
    localStorage.clear();
    fetchMock = jest.fn();
    (global as any).fetch = fetchMock;
  });

  afterEach(() => {
    jest.resetAllMocks();
  });

  it('401 后自动重新登录并重试，请求最终成功', async () => {
    seedSession('stale-token');
    fetchMock
      .mockResolvedValueOnce(unauthorized()) // 第一次：旧凭证被拒
      .mockResolvedValueOnce(
        fakeResponse(200, {
          token: 'fresh-token',
          tenant_id: 'ui-tenant',
          user_id: 'ui-user',
          roles: ['user'],
          expires_in: 3600,
        })
      ) // dev-login
      .mockResolvedValueOnce(fakeResponse(200, { files: [{ file_id: 'f1', filename: 'a.md' }], total: 1 }));

    const data = await api.listFiles();

    expect(data.total).toBe(1);
    expect(fetchMock).toHaveBeenCalledTimes(3);
    expect(fetchMock.mock.calls[1][0]).toContain('/v1/auth/dev-login');
    // 重试必须带上新令牌，而不是继续用死 token
    const retryHeaders = fetchMock.mock.calls[2][1].headers as Record<string, string>;
    expect(retryHeaders.Authorization).toBe('Bearer fresh-token');
    expect(JSON.parse(localStorage.getItem(SESSION_KEY) as string).token).toBe('fresh-token');
  });

  it('模型配置接口同样能自愈（截图里「检测中…」的直接原因）', async () => {
    seedSession();
    fetchMock
      .mockResolvedValueOnce(unauthorized())
      .mockResolvedValueOnce(
        fakeResponse(200, {
          token: 'fresh-token',
          tenant_id: 'ui-tenant',
          user_id: 'ui-user',
          roles: [],
          expires_in: 3600,
        })
      )
      .mockResolvedValueOnce(fakeResponse(200, { llm: { configured: true, model: 'qwen3.8-27b' } }));

    const settings = await api.getSettings();
    expect(settings.llm.configured).toBe(true);
  });

  it('并发 401 只触发一次登录', async () => {
    seedSession();
    fetchMock
      .mockResolvedValueOnce(unauthorized())
      .mockResolvedValueOnce(unauthorized())
      .mockResolvedValueOnce(
        fakeResponse(200, {
          token: 'fresh-token',
          tenant_id: 'ui-tenant',
          user_id: 'ui-user',
          roles: [],
          expires_in: 3600,
        })
      )
      .mockResolvedValue(fakeResponse(200, { files: [], total: 0 }));

    await Promise.all([api.listFiles(), api.listFiles()]);

    const loginCalls = fetchMock.mock.calls.filter(([url]) => String(url).includes('/v1/auth/dev-login'));
    expect(loginCalls).toHaveLength(1);
  });

  it('重新登录也被拒时抛出真实错误，不吞异常', async () => {
    seedSession();
    fetchMock
      .mockResolvedValueOnce(unauthorized())
      .mockResolvedValueOnce(fakeResponse(403, { error: { code: 'FORBIDDEN', message: '生产环境未开放开发登录' } }));

    let caught: any = null;
    try {
      await api.listFiles();
    } catch (e) {
      caught = e;
    }
    expect(caught).toBeInstanceOf(ApiError);
    expect(caught.status).toBe(403);
    expect(caught.message).toBe('生产环境未开放开发登录');
  });

  it('本地无会话时直接登录，不先打一次 401', async () => {
    fetchMock
      .mockResolvedValueOnce(
        fakeResponse(200, {
          token: 'fresh-token',
          tenant_id: 'ui-tenant',
          user_id: 'ui-user',
          roles: [],
          expires_in: 3600,
        })
      )
      .mockResolvedValueOnce(fakeResponse(200, { files: [], total: 0 }));

    await api.listFiles();
    expect(String(fetchMock.mock.calls[0][0])).toContain('/v1/auth/dev-login');
  });
});
