import { useEffect, useRef, useState } from 'react'
import { ChevronDown, FileAudio, FileText, FolderOpen, Loader2, MessageSquare, Search, X } from 'lucide-react'
import { useApp } from '../../stores/app'
import { formatBytes, formatTimestamp, isAudioName, isImageName } from '../../lib/format'
import ImageViewerModal from './ImageViewerModal'

const KINDS = [
  { id: '', label: 'All', empty: 'No files yet.' },
  { id: 'images', label: 'Images', empty: 'No images yet.' },
  { id: 'audio', label: 'Audio', empty: 'No audio yet.' },
  { id: 'files', label: 'Files', empty: 'No files yet.' },
]

function FileRow({ message, serverScope, onView, onJump }) {
  const { attachment, author, channel_name, created_at } = message
  const image = isImageName(attachment.name)
  const audio = isAudioName(attachment.name)
  return (
    <li className="flex items-center gap-3 px-3 py-2 rounded-lg bg-[#2b2d31] hover:bg-[#35373c] transition">
      {image ? (
        <button
          type="button"
          onClick={onView}
          title="View image"
          className="w-12 h-12 rounded-md overflow-hidden shrink-0 border border-black/20 bg-[#1e1f22]"
        >
          <img
            src={attachment.url}
            alt={attachment.name}
            loading="lazy"
            fetchpriority="low"
            className="w-full h-full object-cover"
          />
        </button>
      ) : (
        <span className="w-12 h-12 rounded-md bg-[#5865f2]/20 flex items-center justify-center shrink-0">
          {audio ? (
            <FileAudio className="w-5 h-5 text-[#c9cdfb]" />
          ) : (
            <FileText className="w-5 h-5 text-[#c9cdfb]" />
          )}
        </span>
      )}
      <div className="min-w-0 flex-1">
        <a
          href={attachment.url}
          download={attachment.name}
          target="_blank"
          rel="noopener noreferrer"
          className="text-sm text-[#00a8fc] font-medium hover:underline block truncate"
        >
          {attachment.name}
        </a>
        <div className="text-[11px] text-gray-400 flex items-center gap-1.5">
          <span className="truncate">{author.username}</span>
          <span>·</span>
          <span className="shrink-0">{formatBytes(attachment.size)}</span>
          {serverScope && (
            <>
              <span>·</span>
              <span className="truncate">#{channel_name}</span>
            </>
          )}
          <span>·</span>
          <span className="shrink-0">{formatTimestamp(created_at)}</span>
        </div>
      </div>
      {audio && (
        <audio controls src={attachment.url} preload="metadata" className="w-44 sm:w-56 h-8 shrink-0" />
      )}
      <button
        type="button"
        onClick={onJump}
        title="Jump to message"
        className="p-1.5 rounded text-gray-400 hover:text-white hover:bg-[#2b2d31] transition shrink-0"
      >
        <MessageSquare className="w-4 h-4" />
      </button>
    </li>
  )
}

export default function FilesModal({ channelId, onClose }) {
  const { serverDetail, fetchFiles, jumpToMessage } = useApp()
  const [kind, setKind] = useState('')
  const [items, setItems] = useState(null)
  const [hasMore, setHasMore] = useState(false)
  const [loading, setLoading] = useState(false)
  const [error, setError] = useState('')
  const [viewing, setViewing] = useState(null)
  const [search, setSearch] = useState('')
  const [query, setQuery] = useState('')
  const searchTimer = useRef(null)
  const serverScope = channelId == null
  const channelName = serverDetail?.channels.find((c) => c.id === channelId)?.name
  const title = serverScope
    ? `Files in ${serverDetail?.name || 'server'}`
    : `Files in #${channelName || 'channel'}`
  const activeKind = KINDS.find((k) => k.id === kind)

  useEffect(() => () => clearTimeout(searchTimer.current), [])

  const handleSearch = (e) => {
    const value = e.target.value
    setSearch(value)
    clearTimeout(searchTimer.current)
    searchTimer.current = setTimeout(() => setQuery(value.trim()), 300)
  }

  const clearSearch = () => {
    clearTimeout(searchTimer.current)
    setSearch('')
    setQuery('')
  }

  useEffect(() => {
    const onKey = (e) => {
      if (e.key === 'Escape' && !viewing) onClose()
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [onClose, viewing])

  useEffect(() => {
    let cancelled = false
    setLoading(true)
    setError('')
    setItems(null)
    fetchFiles({ channelId, kind, q: query })
      .then((data) => {
        if (cancelled) return
        setItems(data.results)
        setHasMore(data.has_more)
      })
      .catch(() => {
        if (!cancelled) setError('Could not load files.')
      })
      .finally(() => {
        if (!cancelled) setLoading(false)
      })
    return () => {
      cancelled = true
    }
  }, [channelId, kind, query, fetchFiles])

  const loadMore = async () => {
    setLoading(true)
    try {
      const data = await fetchFiles({ channelId, kind, q: query, before: items[items.length - 1].id })
      setItems((current) => [...current, ...data.results])
      setHasMore(data.has_more)
    } catch {
      setError('Could not load more files.')
    } finally {
      setLoading(false)
    }
  }

  const jump = async (message) => {
    onClose()
    await jumpToMessage(message.channel, message.id)
  }

  return (
    <>
      <div
        className="fixed inset-0 bg-black/70 backdrop-blur-sm flex items-center justify-center p-4 z-50"
        onClick={onClose}
      >
        <div
          className="bg-[#313338]/95 backdrop-blur-xl w-full max-w-3xl h-[80vh] rounded-lg shadow-2xl border border-white/10 flex flex-col overflow-hidden"
          onClick={(e) => e.stopPropagation()}
        >
          <div className="flex items-center justify-between gap-3 px-5 py-4 border-b border-[#1f2023] shrink-0">
            <div className="flex items-center gap-2.5 min-w-0">
              <FolderOpen className="w-5 h-5 text-gray-400 shrink-0" />
              <h3 className="text-lg font-bold text-white truncate">{title}</h3>
              {items && (
                <span className="text-xs text-gray-500 shrink-0">
                  {items.length}
                  {hasMore ? '+' : ''}
                </span>
              )}
            </div>
            <button onClick={onClose} className="p-1 text-gray-400 hover:text-white transition shrink-0">
              <X className="w-4 h-4" />
            </button>
          </div>

          <div className="flex flex-wrap items-center gap-2 px-5 py-3 border-b border-[#1f2023] shrink-0">
            <div className="flex items-center gap-1.5">
              {KINDS.map((k) => (
                <button
                  key={k.id}
                  type="button"
                  onClick={() => setKind(k.id)}
                  className={`px-3 py-1 rounded-full text-xs font-medium transition ${
                    kind === k.id
                      ? 'bg-[#5865f2] text-white'
                      : 'bg-[#2b2d31] text-gray-300 hover:bg-[#35373c]'
                  }`}
                >
                  {k.label}
                </button>
              ))}
            </div>
            <div className="relative flex-1 min-w-44">
              <Search className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-500 pointer-events-none" />
              <input
                value={search}
                onChange={handleSearch}
                onKeyDown={(e) => {
                  if (e.key === 'Escape' && search) {
                    e.stopPropagation()
                    clearSearch()
                  }
                }}
                placeholder="Search by file name"
                className="w-full bg-[#1e1f22] rounded-lg pl-9 pr-8 py-1.5 text-sm text-gray-100 placeholder-gray-500 focus:outline-none focus:ring-1 focus:ring-[#5865f2]"
              />
              {search && (
                <button
                  type="button"
                  onClick={clearSearch}
                  title="Clear"
                  className="absolute right-2 top-1/2 -translate-y-1/2 p-0.5 text-gray-500 hover:text-white transition"
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              )}
            </div>
          </div>

          <div className="flex-1 min-h-0 overflow-y-auto p-5">
            {items === null ? (
              error ? (
                <p className="text-sm text-red-400 text-center py-10">{error}</p>
              ) : (
                <div className="flex justify-center py-10">
                  <Loader2 className="w-6 h-6 animate-spin text-gray-400" />
                </div>
              )
            ) : items.length === 0 ? (
              <p className="text-sm text-gray-400 text-center py-10">
                {query ? `No results for "${query}"` : activeKind.empty}
              </p>
            ) : kind === 'images' ? (
              <div className="grid grid-cols-2 sm:grid-cols-3 md:grid-cols-4 gap-3">
                {items.map((m) => (
                  <button
                    key={m.id}
                    type="button"
                    onClick={() => setViewing(m.attachment)}
                    title={m.attachment.name}
                    className="aspect-square rounded-lg overflow-hidden border border-black/20 bg-[#2b2d31] hover:border-[#5865f2]/60 transition"
                  >
                    <img
                      src={m.attachment.url}
                      alt={m.attachment.name}
                      loading="lazy"
                      fetchpriority="low"
                      className="w-full h-full object-cover"
                    />
                  </button>
                ))}
              </div>
            ) : (
              <ul className="space-y-1">
                {items.map((m) => (
                  <FileRow
                    key={m.id}
                    message={m}
                    serverScope={serverScope}
                    onView={() => setViewing(m.attachment)}
                    onJump={() => jump(m)}
                  />
                ))}
              </ul>
            )}
            {items !== null && items.length > 0 && (hasMore || loading) && (
              <div className="flex justify-center pt-4">
                <button
                  type="button"
                  onClick={loadMore}
                  disabled={loading}
                  className="flex items-center gap-1.5 text-xs font-medium px-3 py-1.5 rounded-full bg-[#2b2d31] text-gray-300 hover:bg-[#5865f2] hover:text-white disabled:opacity-50 transition"
                >
                  {loading ? (
                    <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  ) : (
                    <ChevronDown className="w-3.5 h-3.5" />
                  )}
                  Load more
                </button>
              </div>
            )}
            {items !== null && items.length > 0 && error && (
              <p className="text-xs text-red-400 text-center pt-3">{error}</p>
            )}
          </div>
        </div>
      </div>
      {viewing && <ImageViewerModal attachment={viewing} onClose={() => setViewing(null)} />}
    </>
  )
}
