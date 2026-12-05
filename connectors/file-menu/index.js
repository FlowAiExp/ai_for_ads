/**
 * Host side of the file-tree context actions. The panel itself runs in the
 * browser; this module owns the one mutation the panel cannot do there:
 * renaming a workspace file through the composed filesystem.
 *
 * The client calls the authenticated Connection channel `/file-menu`:
 *   method  "rename"
 *   payload { args: { sessionId, path, name } }
 * and receives a ConnectionRpcHandlerResult.
 */
import { rename as renameHostPath } from 'node:fs/promises'
import nodePath from 'node:path'

export const name = 'file-menu'
export const inject = ['connection', 'fs', 'sessions', 'sandboxPolicy']

const CHANNEL = '/file-menu'
const MAX_NAME_BYTES = 255

/** One user-correctable refusal with a stable code the client localizes. */
class FileMenuError extends Error {
  constructor(code, message) {
    super(message)
    this.code = code
  }
}

function refuse(code, message) {
  return new FileMenuError(code, message)
}

function failure(code, message) {
  return { ok: false, error: { code, message, details: {} } }
}

/**
 * Resolve the Session's workspace root without loading its body.
 * Mirrors the workspace-files scope rule: a live Session answers from the
 * sandbox policy, a stored one from its cached or header directory.
 */
async function workspaceRootOf(ctx, sessionId, signal) {
  const live = ctx.get('sessions')?.get(sessionId)
  if (live !== undefined) return ctx.sandboxPolicy.resolve({ session: live }).workspaceRoot
  const persistence = ctx.get('sessionPersistence')
  if (persistence === undefined) return undefined
  const stored = await persistence.stat(sessionId, { signal }).catch(() => undefined)
  if (stored === undefined) return undefined
  const cached = ctx.get('sessionProjectionCache')
    ?.cachedSnapshot(stored.header, ['workingDirectory'])?.values.workingDirectory
  return cached ?? stored.header.cwd ?? ctx.sandboxPolicy.workspaceRoot
}

function validateName(value) {
  if (typeof value !== 'string') throw refuse('file-menu/invalid-name', 'The new name must be a string')
  if (value.length === 0 || value.trim() === '') throw refuse('file-menu/invalid-name', 'The new name cannot be empty')
  if (Buffer.byteLength(value, 'utf8') > MAX_NAME_BYTES) throw refuse('file-menu/invalid-name', 'The new name is too long')
  if (value === '.' || value === '..') throw refuse('file-menu/invalid-name', 'The new name cannot be "." or ".."')
  if (/[\\/\u0000-\u001f\u007f]/u.test(value)) throw refuse('file-menu/invalid-name', 'The new name cannot contain a path separator or control character')
  return value
}

/** Whether `candidate` is the root itself or below it. */
function within(root, candidate) {
  const relative = nodePath.relative(root, candidate)
  return relative !== '' && !relative.startsWith('..') && !nodePath.isAbsolute(relative)
}

async function renameFile(ctx, args, signal) {
  if (args === null || typeof args !== 'object') throw refuse('file-menu/invalid-request', 'Expected arguments')
  const { sessionId, path: requestedPath, name } = args
  if (typeof sessionId !== 'string' || sessionId === '') throw refuse('file-menu/invalid-request', 'Expected a session id')
  if (typeof requestedPath !== 'string' || requestedPath === '') throw refuse('file-menu/invalid-request', 'Expected a file path')
  validateName(name)

  const root = await workspaceRootOf(ctx, sessionId, signal)
  if (typeof root !== 'string' || root === '') throw refuse('file-menu/no-workspace', 'The session has no workspace directory')

  // Lexical containment first: the request must not leave the workspace even
  // to stat an outside path. The canonical check below repeats it after
  // resolution, where symlinked workspace components are already folded.
  const lexicalRoot = nodePath.resolve(root)
  const lexicalPath = nodePath.resolve(lexicalRoot, requestedPath)
  if (!within(lexicalRoot, lexicalPath)) throw refuse('file-menu/outside', 'The file is outside the workspace')

  const before = await ctx.fs.lstat(lexicalPath, {}, signal)
  if (before === undefined) throw refuse('file-menu/not-found', 'The file no longer exists')
  if (before.type === 'symlink') throw refuse('file-menu/symlink', 'A symbolic link cannot be renamed here')
  if (before.type !== 'file') throw refuse('file-menu/not-file', 'Only regular files can be renamed')

  const rootTarget = await ctx.fs.resolve(root, { signal })
  const rootPath = ctx.fs.processPath(rootTarget)
  const source = await ctx.fs.resolve(lexicalPath, { signal })
  const sourcePath = ctx.fs.processPath(source)
  if (!within(rootPath, sourcePath)) throw refuse('file-menu/outside', 'The file is outside the workspace')

  const destinationPath = nodePath.join(nodePath.dirname(sourcePath), name)
  if (destinationPath === sourcePath) return { name, path: nodePath.relative(rootPath, sourcePath).split(nodePath.sep).join('/') }

  // A case-only rename names the same file on a case-insensitive filesystem,
  // so the destination probe sees the source and must not count as a collision.
  const caseOnly = (process.platform === 'darwin' || process.platform === 'win32')
    && sourcePath !== destinationPath && sourcePath.toLowerCase() === destinationPath.toLowerCase()
  const existing = await ctx.fs.lstat(destinationPath, {}, signal)
  if (existing !== undefined && !caseOnly) throw refuse('file-menu/exists', 'A file with that name already exists')

  // The composed fs move path is text-only; a rename must also carry images,
  // videos and other binary files, so this local plugin renames the resolved
  // host path directly after the checks above.
  await renameHostPath(sourcePath, destinationPath)
  return {
    name,
    path: nodePath.relative(rootPath, destinationPath).split(nodePath.sep).join('/'),
  }
}

/** Register the authenticated rename channel for the page. */
export function apply(ctx) {
  ctx.connection.rpc.handle(CHANNEL, async (method, payload, signal, peer) => {
    if (peer?.principal?.kind !== 'owner') return failure('remote-access/denied', 'An authenticated owner is required')
    if (method !== 'rename') return failure('file-menu/not-found', `Unknown file-menu method: ${String(method)}`)
    const args = payload !== null && typeof payload === 'object' ? payload.args : undefined
    try {
      return { ok: true, value: await renameFile(ctx, args, signal) }
    } catch (error) {
      const code = typeof error?.code === 'string' ? error.code : 'file-menu/failed'
      return failure(code, error instanceof Error ? error.message : String(error))
    }
  })
}

export { renameFile, validateName }
