window.__ModuleLoader__.load({
  id: '@local/unread-badge',
  factory() {
    return {
      inject: ['sessions'],
      apply(ctx) {
        const badge = window.dshDesktop?.badge
        if (badge === undefined) return

        let shown = false
        const visible = () => document.visibilityState === 'visible' && document.hasFocus()
        const setBadge = (next) => {
          if (next === shown) return
          shown = next
          Promise.resolve(badge.set(next)).catch(() => {})
        }
        const clearWhenVisible = () => {
          if (visible()) setBadge(false)
        }

        window.addEventListener('focus', clearWhenVisible)
        document.addEventListener('visibilitychange', clearWhenVisible)

        const running = new Map()
        const observe = () => {
          const snapshot = ctx.sessions.list.getSnapshot()
          for (const row of Object.values(snapshot.byId)) {
            const previous = running.get(row.id)
            if (previous === true && row.running === false && !visible()) setBadge(true)
            running.set(row.id, row.running)
          }
        }
        observe()
        const unsubscribe = ctx.sessions.list.subscribe(observe)

        ctx.effect(() => () => {
          unsubscribe()
          window.removeEventListener('focus', clearWhenVisible)
          document.removeEventListener('visibilitychange', clearWhenVisible)
          setBadge(false)
        }, 'unread badge: Dock attention')
      },
    }
  },
})
