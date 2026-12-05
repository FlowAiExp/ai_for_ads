/**
 * Browser side of the file-tree context actions. Adds two entries to a file
 * row's context menu:
 *
 *   - copy the file name to the clipboard;
 *   - rename the file in place, through the Host's `/file-menu` RPC channel.
 *
 * Everything here runs in the page; file mutation is the Host's job.
 */
window.__ModuleLoader__.load({
  id: '@local/file-menu',
  factory() {
    const zh = {
      copyName: '复制文件名',
      rename: '重命名…',
      copied: '已复制文件名',
      copyFailed: '复制失败',
      dialogTitle: '重命名文件',
      cancel: '取消',
      confirm: '重命名',
      invalid: '文件名无效',
      exists: '同名文件已存在',
      outside: '只能重命名工作区内的文件',
      noWorkspace: '找不到会话工作区',
      notFile: '只能重命名文件',
      notFound: '文件不存在',
      symlink: '不能重命名符号链接',
      partial: '新文件已写入，但原文件未能删除',
      failed: '重命名失败',
      renamed: '已重命名为 {name}',
    }
    const en = {
      copyName: 'Copy file name',
      rename: 'Rename…',
      copied: 'File name copied',
      copyFailed: 'Could not copy the file name',
      dialogTitle: 'Rename file',
      cancel: 'Cancel',
      confirm: 'Rename',
      invalid: 'Invalid file name',
      exists: 'A file with that name already exists',
      outside: 'Only files in the workspace can be renamed',
      noWorkspace: 'The session has no workspace directory',
      notFile: 'Only regular files can be renamed',
      notFound: 'The file no longer exists',
      symlink: 'A symbolic link cannot be renamed here',
      partial: 'The new file was written, but the original was not removed',
      failed: 'Rename failed',
      renamed: 'Renamed to {name}',
    }

    function baseName(path) {
      const trimmed = String(path).replace(/[\\/]+$/u, '')
      const at = Math.max(trimmed.lastIndexOf('/'), trimmed.lastIndexOf('\\'))
      return at === -1 ? trimmed : trimmed.slice(at + 1)
    }

    function errorMessage(t, error) {
      switch (error?.code) {
        case 'file-menu/invalid-name':
        case 'file-menu/invalid-request': return t('invalid')
        case 'file-menu/exists': return t('exists')
        case 'file-menu/outside': return t('outside')
        case 'file-menu/no-workspace': return t('noWorkspace')
        case 'file-menu/not-file': return t('notFile')
        case 'file-menu/not-found': return t('notFound')
        case 'file-menu/symlink': return t('symlink')
        case 'file-menu/partial': return t('partial')
        default: return error?.message ? String(error.message) : t('failed')
      }
    }

    function localProblem(name) {
      if (name.trim() === '') return 'empty'
      if (name === '.' || name === '..') return 'segments'
      if (/[\\/\u0000-\u001f\u007f]/u.test(name)) return 'separators'
      if (new TextEncoder().encode(name).length > 255) return 'long'
      return undefined
    }

    async function writeClipboard(text) {
      try {
        await navigator.clipboard.writeText(text)
        return true
      } catch (_error) {
        // Older or permission-limited surfaces still allow the legacy path.
      }
      const area = document.createElement('textarea')
      area.value = text
      area.setAttribute('readonly', '')
      area.style.cssText = 'position:fixed;top:-1000px;left:-1000px;opacity:0;'
      document.body.append(area)
      area.select()
      let copied = false
      try { copied = document.execCommand('copy') } catch (_error) { copied = false }
      area.remove()
      return copied
    }

    function button(label, tone) {
      const element = document.createElement('button')
      element.type = 'button'
      element.textContent = label
      element.style.cssText = tone === 'primary'
        ? 'height:32px;padding:0 14px;border:0;border-radius:8px;background:var(--dsw-alias-state-business-primary,#4176e6);color:#fff;font:inherit;font-size:13px;cursor:pointer;'
        : 'height:32px;padding:0 14px;border:0.5px solid var(--dsw-alias-border-l3,rgba(0,0,0,.16));border-radius:8px;background:transparent;color:inherit;font:inherit;font-size:13px;cursor:pointer;'
      return element
    }

    function openRename(ctx, t, target) {
      if (document.querySelector('[data-file-menu-dialog]') !== null) return
      const current = baseName(target.path)
      const previous = document.activeElement

      const overlay = document.createElement('div')
      overlay.dataset.fileMenuDialog = ''
      overlay.setAttribute('role', 'dialog')
      overlay.setAttribute('aria-modal', 'true')
      overlay.setAttribute('aria-label', t('dialogTitle'))
      overlay.style.cssText = 'position:fixed;inset:0;z-index:2147483000;display:flex;align-items:center;justify-content:center;padding:16px;background:rgba(0,0,0,.28);'

      const card = document.createElement('div')
      card.style.cssText = 'box-sizing:border-box;width:min(92vw,420px);padding:18px;border:0.5px solid var(--dsw-alias-border-l2,rgba(0,0,0,.12));border-radius:12px;background:var(--dsw-alias-bg-layer-1,#fff);color:var(--dsw-alias-label-primary,#222);font:inherit;box-shadow:0 12px 40px rgba(0,0,0,.18);'

      const title = document.createElement('div')
      title.textContent = t('dialogTitle')
      title.style.cssText = 'margin-bottom:12px;font-size:14px;font-weight:600;'

      const input = document.createElement('input')
      input.type = 'text'
      input.value = current
      input.spellcheck = false
      input.autocomplete = 'off'
      input.setAttribute('aria-label', t('dialogTitle'))
      input.style.cssText = 'box-sizing:border-box;width:100%;height:34px;padding:0 10px;border:1px solid var(--dsw-alias-border-l3,rgba(0,0,0,.2));border-radius:8px;background:var(--dsw-alias-bg-base,#fff);color:inherit;font:inherit;font-size:13px;outline:none;'

      const error = document.createElement('div')
      error.style.cssText = 'min-height:18px;margin-top:6px;color:var(--dsw-alias-state-error-primary,#c62828);font-size:12px;line-height:18px;'

      const actions = document.createElement('div')
      actions.style.cssText = 'display:flex;justify-content:flex-end;gap:8px;margin-top:10px;'

      const cancel = button(t('cancel'), 'ghost')
      const confirm = button(t('confirm'), 'primary')
      actions.append(cancel, confirm)
      card.append(title, input, error, actions)
      overlay.append(card)
      document.body.append(overlay)

      let busy = false
      const close = (restoreFocus = true) => {
        overlay.remove()
        if (restoreFocus && previous instanceof HTMLElement && previous.isConnected) previous.focus()
      }
      const setBusy = (value) => {
        busy = value
        input.disabled = value
        cancel.disabled = value
        confirm.disabled = value
        confirm.textContent = value ? '…' : t('confirm')
      }
      const showError = (message) => { error.textContent = message }

      const submit = async () => {
        if (busy) return
        const name = input.value
        const problem = localProblem(name)
        if (problem !== undefined) {
          showError(problem === 'long' ? t('invalid') : t('invalid'))
          input.focus()
          return
        }
        setBusy(true)
        showError('')
        try {
          const result = await ctx.connection.rpc.call('/file-menu', 'rename', {
            args: { sessionId: target.sessionId, path: target.path, name },
          })
          if (result?.ok !== true) {
            showError(errorMessage(t, result?.error))
            setBusy(false)
            input.focus()
            return
          }
          close()
          ctx.contextMenus.notify(t('renamed', { name }), true)
        } catch (_error) {
          showError(t('failed'))
          setBusy(false)
          input.focus()
        }
      }

      cancel.addEventListener('click', () => { if (!busy) close() })
      confirm.addEventListener('click', () => { void submit() })
      input.addEventListener('input', () => { if (error.textContent !== '') error.textContent = '' })
      overlay.addEventListener('keydown', (event) => {
        event.stopPropagation()
        if (busy) return
        if (event.key === 'Escape') {
          event.preventDefault()
          close()
          return
        }
        if (event.key !== 'Enter') return
        if (event.target === cancel) {
          event.preventDefault()
          close()
          return
        }
        if (event.target === confirm || event.target === input || event.target === overlay) {
          event.preventDefault()
          void submit()
        }
      }, true)
      overlay.addEventListener('keyup', (event) => { event.stopPropagation() }, true)
      overlay.addEventListener('pointerdown', (event) => {
        if (event.target === overlay && !busy) close()
      })

      requestAnimationFrame(() => {
        input.focus()
        const dot = current.lastIndexOf('.')
        input.setSelectionRange(0, dot > 0 ? dot : current.length)
      })
      // The closing context menu restores focus to its row after its own
      // transition; take focus back once that has settled.
      setTimeout(() => {
        if (!overlay.isConnected || busy) return
        input.focus()
        const dot = current.lastIndexOf('.')
        input.setSelectionRange(0, dot > 0 ? dot : current.length)
      }, 220)
    }

    return {
      inject: ['connection', 'contextMenus', 'locale'],
      apply(ctx) {
        ctx.effect(() => ctx.locale.register('fileMenu', {
          zh, en, ja: en, es: en, fr: en, de: en, ru: en, pt: en,
        }), 'file-menu: locale')
        const t = ctx.locale.bind('fileMenu')

        ctx.effect(() => ctx.contextMenus.register({
          id: 'file-menu.actions',
          target: 'file',
          order: 150,
          resolve: (target) => {
            const path = typeof target?.path === 'string' ? target.path : ''
            if (path === '') return []
            const name = baseName(path)
            return [
              {
                id: 'file-menu.copy-name',
                label: t('copyName'),
                run: async () => {
                  const copied = await writeClipboard(name)
                  ctx.contextMenus.notify(copied ? t('copied') : t('copyFailed'), copied)
                },
              },
              {
                id: 'file-menu.rename',
                label: t('rename'),
                run: () => { openRename(ctx, t, target) },
              },
            ]
          },
        }), 'file-menu: context actions')
      },
    }
  },
})
