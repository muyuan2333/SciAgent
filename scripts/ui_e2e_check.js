/**
 * 无依赖 UI 冒烟测试：用 Chrome DevTools Protocol 驱动真实浏览器点「批准」，
 * 验证 HITL 卡片 → 后端裁决 → 事件流推进 → 运行完成 这条链路在 UI 上真的跑通。
 *
 * 前置：
 *   1) 服务已启动：python scripts/start_server.py --no-reload --port 8000
 *   2) Chrome 以远程调试启动：
 *      chrome --headless=new --remote-debugging-port=9222 --user-data-dir=/tmp/cdp-profile about:blank
 *   3) 存在一条等待人工裁决的 run（脚本会自己创建并等待）
 *
 * 用法：node scripts/ui_e2e_check.js [baseUrl] [cdpPort]
 */
const BASE = process.argv[2] || 'http://127.0.0.1:8000';
const CDP_PORT = Number(process.argv[3] || 9222);

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(path, { method = 'GET', token, body } = {}) {
  const res = await fetch(`${BASE}${path}`, {
    method,
    headers: {
      'Content-Type': 'application/json',
      ...(token ? { Authorization: `Bearer ${token}` } : {}),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await res.text();
  if (!res.ok) throw new Error(`${method} ${path} -> ${res.status} ${text.slice(0, 200)}`);
  return text ? JSON.parse(text) : {};
}

async function connectCdp() {
  let targets = [];
  for (let i = 0; i < 30; i += 1) {
    try {
      targets = await (await fetch(`http://127.0.0.1:${CDP_PORT}/json/list`)).json();
      if (targets.some((t) => t.type === 'page')) break;
    } catch {
      /* 等 Chrome 起来 */
    }
    await sleep(500);
  }
  const page = targets.find((t) => t.type === 'page');
  if (!page) throw new Error('未找到可调试页面，请确认 Chrome 已用 --remote-debugging-port 启动');

  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((res, rej) => {
    ws.onopen = res;
    ws.onerror = () => rej(new Error('CDP WebSocket 连接失败'));
  });

  let seq = 0;
  const pending = new Map();
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      msg.error ? reject(new Error(JSON.stringify(msg.error))) : resolve(msg.result);
    }
  };
  const send = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const id = ++seq;
      pending.set(id, { resolve, reject });
      ws.send(JSON.stringify({ id, method, params }));
    });
  return { send, close: () => ws.close() };
}

const evaluate = async (cdp, expression) => {
  const r = await cdp.send('Runtime.evaluate', {
    expression,
    returnByValue: true,
    awaitPromise: true,
  });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.text || 'JS 执行异常');
  return r.result?.value;
};

async function waitFor(cdp, expr, label, timeoutMs = 40000) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    if (await evaluate(cdp, expr)) return true;
    await sleep(400);
  }
  throw new Error(`等待超时：${label}`);
}

async function main() {
  const session = await api('/v1/auth/dev-login', { method: 'POST', body: {} });
  const token = session.token;
  const run = await api('/v1/runs', {
    method: 'POST',
    token,
    body: { goal: 'UI 冒烟：评估机器学习在药物发现中的证据强度' },
  });
  const runId = run.run_id;
  console.log(`[1/6] 已创建运行 ${runId}`);

  const cdp = await connectCdp();
  await cdp.send('Page.enable');
  await cdp.send('Runtime.enable');
  await cdp.send('Emulation.setDeviceMetricsOverride', {
    width: 1680,
    height: 1180,
    deviceScaleFactor: 1,
    mobile: false,
  });
  await cdp.send('Page.navigate', { url: `${BASE}/?run=${encodeURIComponent(runId)}` });
  console.log('[2/6] 已打开控制台页面');

  await waitFor(
    cdp,
    `!!document.querySelector('[data-testid="hitl-card"]')`,
    'HITL 卡片出现'
  );
  console.log('[3/6] HITL 卡片已渲染');

  const clicked = await evaluate(
    cdp,
    `(() => {
       const btn = document.querySelector('[data-testid="hitl-approve"]');
       if (!btn || btn.disabled) return false;
       btn.click();
       return true;
     })()`
  );
  if (!clicked) throw new Error('未找到可点击的「批准」按钮');
  console.log('[4/6] 已点击「批准」');

  const banner = await evaluate(
    cdp,
    `document.querySelector('[data-testid="error-banner"]')?.textContent ?? ''`
  );
  if (banner) console.log(`⚠ 界面错误提示：${banner}`);

  await waitFor(
    cdp,
    `document.querySelector('[data-testid="run-status"]')?.textContent?.trim() === '已完成'`,
    '运行完成',
    60000
  );
  console.log('[5/6] 运行已完成（界面状态徽标显示 已完成）');

  const state = await api(`/v1/runs/${runId}/state`, { token });
  const events = await api(`/v1/runs/${runId}/events/history?after_event_id=0&limit=500`, { token });
  const types = (events.items || []).map((e) => e.type);
  const ok = state.stage === 'done' && types.includes('run.finished');
  console.log(
    `[6/6] 后端核对：stage=${state.stage} 事件=${types.length} ` +
      `run.finished=${types.includes('run.finished')}`
  );

  await evaluate(
    cdp,
    `(() => {
       document.querySelectorAll('.overflow-y-auto').forEach((el) => { el.scrollTop = 0; });
       window.scrollTo(0, 0);
       return true;
     })()`
  );
  await sleep(300);
  const shot = await cdp.send('Page.captureScreenshot', { format: 'png' });
  const fs = require('fs');
  const out = require('path').join(require('os').tmpdir(), 'sciagent_ui_e2e.png');
  fs.writeFileSync(out, Buffer.from(shot.data, 'base64'));
  console.log(`截图：${out}`);

  cdp.close();
  if (!ok) process.exitCode = 1;
  console.log(ok ? '✅ UI 端到端冒烟通过' : '❌ 后端状态未达预期');
}

main().catch((e) => {
  console.error('❌', e.message);
  process.exitCode = 1;
});
