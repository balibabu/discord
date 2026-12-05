import { isCompressibleImage } from '../../lib/imageCompress'
import PendingAttachment from './PendingAttachment'

export default function PendingAttachments({ attachments, compress, onToggleCompress, onRemove }) {
  const hasImages = attachments.some((a) => isCompressibleImage(a.file))
  return (
    <div className="flex items-center gap-2 pb-2 mb-2 border-b border-black/20">
      <div className="flex flex-wrap gap-2 min-w-0">
        {attachments.map((item) => (
          <PendingAttachment key={item.id} item={item} onRemove={() => onRemove(item.id)} />
        ))}
      </div>
      {hasImages && (
        <button
          type="button"
          role="switch"
          aria-checked={compress}
          onClick={onToggleCompress}
          title={
            compress
              ? 'Compress: shrink to at most 2048px and re-encode as JPEG. Click to send originals.'
              : 'Original quality: images are sent untouched. Click to compress.'
          }
          className="ml-auto flex items-center gap-1.5 shrink-0 text-[11px] font-medium text-gray-400 hover:text-gray-200 transition"
        >
          Compress
          <span className={`relative w-7 h-4 rounded-full transition ${compress ? 'bg-[#23a55a]' : 'bg-black/40'}`}>
            <span
              className={`absolute top-0.5 left-0.5 w-3 h-3 rounded-full bg-white shadow transition-transform ${compress ? 'translate-x-3' : ''}`}
            />
          </span>
        </button>
      )}
    </div>
  )
}
