import { useEffect, useState } from 'react'
import {
  BellRing,
  Check,
  Mail,
  RefreshCw,
  TriangleAlert,
  type LucideIcon,
} from 'lucide-react'
import {
  getAuthUrl,
  getGmailStatus,
  registerWatch,
  triggerFullSync,
  type GmailStatus,
} from '../services/api'

type Action = 'auth' | 'watch' | 'sync'
type Message = { type: 'success' | 'error'; text: string }
type SectionId = 'gmail' | 'push' | 'sync'

const SECTIONS: { id: SectionId; label: string; icon: LucideIcon }[] = [
  { id: 'gmail', label: 'Gmail', icon: Mail },
  { id: 'push', label: 'Push', icon: BellRing },
  { id: 'sync', label: 'Sync', icon: RefreshCw },
]

function errorMessage(error: unknown): string {
  if (typeof error === 'object' && error !== null) {
    const detail = (error as { response?: { data?: { detail?: unknown } } })
      .response?.data?.detail
    if (typeof detail === 'string') return detail
    const message = (error as { message?: unknown }).message
    if (typeof message === 'string') return message
  }
  return 'Something went wrong. Please try again.'
}

function Notice({ message }: { message: Message }) {
  return (
    <p className={`notice ${message.type}`} role="status">
      <span className="icon" aria-hidden>
        {message.type === 'error' ? (
          <TriangleAlert size={15} />
        ) : (
          <Check size={15} />
        )}
      </span>
      {message.text}
    </p>
  )
}

export default function SettingsPage() {
  const [section, setSection] = useState<SectionId>('gmail')
  const [loading, setLoading] = useState<Action | null>(null)
  const [gmailStatus, setGmailStatus] = useState<GmailStatus | null>(null)
  const [gmailStatusError, setGmailStatusError] = useState<string | null>(null)
  const [gmailError, setGmailError] = useState<string | null>(null)
  const [watchMessage, setWatchMessage] = useState<Message | null>(null)
  const [syncMessage, setSyncMessage] = useState<Message | null>(null)

  useEffect(() => {
    let active = true

    getGmailStatus()
      .then((status) => {
        if (active) setGmailStatus(status)
      })
      .catch((error) => {
        if (active) setGmailStatusError(errorMessage(error))
      })

    return () => {
      active = false
    }
  }, [])

  const connectGmail = async () => {
    setLoading('auth')
    setGmailError(null)
    try {
      const url = await getAuthUrl()
      window.location.href = url
    } catch (error) {
      setGmailError(errorMessage(error))
      setLoading(null)
    }
  }

  const registerGmailWatch = async () => {
    setLoading('watch')
    setWatchMessage(null)
    try {
      await registerWatch()
      setWatchMessage({
        type: 'success',
        text: 'Watch registered. Gmail will push new emails automatically.',
      })
    } catch (error) {
      setWatchMessage({ type: 'error', text: errorMessage(error) })
    } finally {
      setLoading(null)
    }
  }

  const runFullSync = async () => {
    setLoading('sync')
    setSyncMessage(null)
    try {
      const result = await triggerFullSync()
      const fetched = result.fetched
      const added = result.processed.length
      const skipped = Math.max(fetched - added, 0)
      setSyncMessage({
        type: 'success',
        text:
          fetched === 0
            ? 'Sync complete. No emails to fetch.'
            : `Sync complete. Refetched ${fetched} email${
                fetched === 1 ? '' : 's'
              } — ${added} new, ${skipped} already tracked.`,
      })
    } catch (error) {
      setSyncMessage({ type: 'error', text: errorMessage(error) })
    } finally {
      setLoading(null)
    }
  }

  const busy = loading !== null

  return (
    <div className="page">
      <header className="page-header">
        <p className="page-eyebrow">Configuration</p>
        <h1 className="page-title">Settings</h1>
        <p className="page-subtitle">
          Connect your inbox and control how new applications are ingested.
        </p>
      </header>

      <div className="tabs" role="tablist" aria-label="Settings sections">
        {SECTIONS.map(({ id, label, icon: Icon }) => (
          <button
            key={id}
            type="button"
            role="tab"
            aria-selected={section === id}
            className={section === id ? 'tab active' : 'tab'}
            onClick={() => setSection(id)}
          >
            <Icon size={15} aria-hidden />
            {label}
          </button>
        ))}
      </div>

      <section className="panel">
        {section === 'gmail' && (
          <>
            <div className="setting">
              <div className="setting-info">
                <span className="setting-title">Gmail connection</span>
                <span className="setting-desc">
                  You'll be redirected to Google to authorize read access to your
                  inbox. Do this once.
                </span>
              </div>
              {gmailStatus === null && !gmailStatusError ? (
                <span className="setting-status" role="status">
                  <span className="spinner sm" /> Checking connection
                </span>
              ) : gmailStatus?.connected ? (
                <div className="gmail-connected" role="status">
                  <span className="gmail-connected-icon" aria-hidden>
                    <Check size={15} />
                  </span>
                  <span className="gmail-connected-copy">
                    <span className="setting-title">Gmail connected</span>
                    <span className="setting-desc">
                      {gmailStatus.email ?? 'Gmail account connected'}
                    </span>
                  </span>
                </div>
              ) : (
                <button
                  type="button"
                  className="btn-primary"
                  onClick={connectGmail}
                  disabled={busy}
                  aria-busy={loading === 'auth'}
                >
                  {loading === 'auth' ? (
                    <>
                      <span className="spinner sm" /> Connecting
                    </>
                  ) : (
                    <>
                      <Mail size={15} aria-hidden /> Connect Gmail
                    </>
                  )}
                </button>
              )}
            </div>
            {gmailStatusError && (
              <Notice message={{ type: 'error', text: gmailStatusError }} />
            )}
            {gmailError && <Notice message={{ type: 'error', text: gmailError }} />}
          </>
        )}

        {section === 'push' && (
          <>
            <div className="setting">
              <div className="setting-info">
                <span className="setting-title">Push notifications</span>
                <span className="setting-desc">
                  Subscribe Gmail to your Pub/Sub topic so new mail is processed
                  as it arrives. Watches expire roughly weekly — re-run before
                  then.
                </span>
              </div>
              <button
                type="button"
                className="btn"
                onClick={registerGmailWatch}
                disabled={busy}
                aria-busy={loading === 'watch'}
              >
                {loading === 'watch' ? (
                  <>
                    <span className="spinner sm" /> Working
                  </>
                ) : (
                  <>
                    <BellRing size={15} aria-hidden /> Register watch
                  </>
                )}
              </button>
            </div>
            {watchMessage && <Notice message={watchMessage} />}
          </>
        )}

        {section === 'sync' && (
          <>
            <div className="setting">
              <div className="setting-info">
                <span className="setting-title">Manual sync</span>
                <span className="setting-desc">
                  Pull recent messages now and run them through the classifier.
                  Use this to backfill history or test without waiting for a
                  push.
                </span>
              </div>
              <button
                type="button"
                className="btn"
                onClick={runFullSync}
                disabled={busy}
                aria-busy={loading === 'sync'}
              >
                {loading === 'sync' ? (
                  <>
                    <span className="spinner sm" /> Syncing
                  </>
                ) : (
                  <>
                    <RefreshCw size={15} aria-hidden /> Run full sync
                  </>
                )}
              </button>
            </div>
            {syncMessage && <Notice message={syncMessage} />}
          </>
        )}
      </section>
    </div>
  )
}
