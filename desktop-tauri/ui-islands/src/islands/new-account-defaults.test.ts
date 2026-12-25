import { describe, expect, it } from 'vitest'
import { newAccountUsageQueryDefaults } from '../../../ui-shared/usage-query-settings'
import { readUsageDraft, usageDraftOf } from './accounts-dialog-usage'
import { defaultProxyDraftForProvider, defaultProxyModeForProvider } from './add-account-proxy'
import { readProxyDraft } from './accounts-proxy-form'

describe('Accio 国内版（accio-cn）新账号默认值', () => {
  it('自动查询余额默认开启且为 24 小时严格固定间隔', () => {
    const defaults = newAccountUsageQueryDefaults('accio-cn')
    expect(defaults).toMatchObject({ enabled: true, interval: 86_400, scheduleMode: 'fixed' })

    const draft = usageDraftOf(null, 'accio-cn')
    expect(draft).toMatchObject({ enabled: true, intervalInput: '24', unit: 'hours', scheduleMode: 'fixed' })

    const result = readUsageDraft(draft)
    expect(result).toEqual({
      value: { enabled: true, interval: 86_400, retries: 3, timeoutSeconds: 60, scheduleMode: 'fixed' },
    })
  })

  it('新账号默认代理为直连', () => {
    expect(defaultProxyModeForProvider('accio-cn')).toBe('direct')
    expect(readProxyDraft(defaultProxyDraftForProvider('accio-cn'))).toEqual({ source: 'direct' })
  })

  it('其它提供商（含 Accio 国际版）保持原有默认：10 分钟 + 系统代理', () => {
    for (const provider of ['accio', 'workbuddy', 'custom-foo']) {
      expect(newAccountUsageQueryDefaults(provider)).toMatchObject({ enabled: true, interval: 600, scheduleMode: 'global' })
      expect(defaultProxyModeForProvider(provider)).toBe('system')
      expect(readProxyDraft(defaultProxyDraftForProvider(provider))).toBeNull()
    }
  })
})
