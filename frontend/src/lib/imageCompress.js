const MAX_EDGE = 2048
const JPEG_QUALITY = 0.85
const MIN_COMPRESS_BYTES = 512 * 1024
const SKIPPED_TYPES = new Set(['image/gif', 'image/svg+xml'])

export function isCompressibleImage(file) {
  return file.type.startsWith('image/') && !SKIPPED_TYPES.has(file.type)
}

export async function compressImage(file) {
  if (!isCompressibleImage(file)) return file
  let bitmap
  try {
    bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' })
  } catch {
    return file
  }
  try {
    const scale = Math.min(1, MAX_EDGE / Math.max(bitmap.width, bitmap.height))
    if (scale === 1 && file.size <= MIN_COMPRESS_BYTES) return file
    const width = Math.round(bitmap.width * scale)
    const height = Math.round(bitmap.height * scale)
    const canvas = document.createElement('canvas')
    canvas.width = width
    canvas.height = height
    const ctx = canvas.getContext('2d')
    if (!ctx) return file
    ctx.fillStyle = '#ffffff'
    ctx.fillRect(0, 0, width, height)
    ctx.imageSmoothingQuality = 'high'
    ctx.drawImage(bitmap, 0, 0, width, height)
    const blob = await new Promise((resolve) => canvas.toBlob(resolve, 'image/jpeg', JPEG_QUALITY))
    if (!blob || blob.size >= file.size) return file
    return new File([blob], jpegName(file.name), { type: 'image/jpeg', lastModified: file.lastModified })
  } finally {
    bitmap.close()
  }
}

function jpegName(name) {
  const base = name.replace(/\.[^./]*$/, '')
  return `${base || 'image'}.jpg`
}

export async function prepareUploads(files, compress) {
  if (!compress) return files
  return Promise.all(files.map((file) => compressImage(file)))
}
