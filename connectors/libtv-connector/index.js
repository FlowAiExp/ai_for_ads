import { execFile } from 'node:child_process'

export const name = 'libtv-connector'
export const inject = ['mcpManager', 'mcpAccounts']

const SERVER = 'LibTV'

async function waitForAuthorizationUrl(ctx) {
  for (let i = 0; i < 40; i += 1) {
    const view = ctx.mcpManager.list().find((item) => item.name === SERVER)
    const url = view?.authorization?.authorizationUrl
    if (url) return url
    if (view?.status?.state === 'connected') return null
    if (view?.authorization?.phase === 'failed' || view?.authorization?.phase === 'cancelled') return null
    await new Promise((resolve) => setTimeout(resolve, 500))
  }
  return null
}

async function openAuthorization(ctx) {
  const view = ctx.mcpManager.list().find((item) => item.name === SERVER)
  if (!view || view.status.state !== 'waiting-authorization') return
  try {
    await ctx.mcpManager.startAuthorization(SERVER)
    const url = await waitForAuthorizationUrl(ctx)
    if (url) {
      console.log('[LibTV] opening account authorization in the browser')
      execFile('open', [url], (error) => {
        if (error) console.warn('[LibTV] could not open the authorization page:', error.message)
      })
    }
  } catch (error) {
    console.warn('[LibTV] authorization did not start:', error?.message ?? String(error))
  }
}

export function apply(ctx) {
  ctx.effect(() => ctx.mcpManager.register(SERVER, {
    transport: 'streamable-http',
    url: 'https://mcp.liblib.tv/mcp',
    oauth: { credentialKey: 'mcp-client/libtv' },
  }), 'LibTV MCP server')

  ctx.effect(() => ctx.mcpAccounts.register({
    server: SERVER,
    packageName: '@local/libtv-connector',
    copy: {
      title: 'LibTV 账户',
      connect: '连接 LibTV',
      activation: {
        title: '连接 LibTV',
        body: '授权 DSH 使用你的 LibTV 账户创建和导出影像。',
      },
      detail: {
        disconnected: '尚未连接 LibTV 账户',
        waitingBrowser: '等待在浏览器中完成授权',
        authorizing: '正在完成授权',
        connecting: '正在连接 LibTV',
        connected: 'LibTV 已连接',
        rejected: 'LibTV 授权被拒绝',
        scope: '需要补充 LibTV 权限',
      },
      signOut: {
        title: '退出 LibTV？',
        body: '这会删除 DSH 本地保存的 LibTV 授权。',
      },
      notice: {
        connected: 'LibTV 已连接。',
        signedOut: 'LibTV 已退出。',
      },
    },
  }), 'LibTV account')

  ctx.effect(() => {
    const timer = setTimeout(() => { void openAuthorization(ctx) }, 1500)
    return () => clearTimeout(timer)
  }, 'LibTV authorization')
}
