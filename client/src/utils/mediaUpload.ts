import { apiUrl } from '../config';
import type { MediaAttachment, MediaAttachmentInput } from '../types';

export interface PresignUploadResponse {
  media_id: string;
  session_id: string;
  bucket: 'in' | 'out' | 'derived';
  filename: string;
  mode: 'put' | 'chunked' | 'local_put';
  upload_url: string;
  head_url?: string;
  complete_url?: string;
  chunk_size: number;
  max_bytes: number;
  exp: number;
}

export interface UploadedMediaResult {
  attachmentInput: MediaAttachmentInput;
  preview: MediaAttachment;
}

export function formatBytes(bytes?: number): string {
  const n = Number(bytes || 0);
  if (!Number.isFinite(n) || n <= 0) return '0 B';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}

export function inferMediaKind(
  mime?: string,
  filename?: string
): 'image' | 'video' | 'audio' | 'document' | 'file' {
  const m = (mime || '').split(';')[0].trim().toLowerCase();
  if (m.startsWith('image/')) return 'image';
  if (m.startsWith('video/')) return 'video';
  if (m.startsWith('audio/')) return 'audio';
  if (
    m === 'application/pdf' ||
    m.startsWith('text/') ||
    m === 'application/json' ||
    m.includes('officedocument')
  ) {
    return 'document';
  }
  const ext = (filename || '').toLowerCase().split('.').pop() || '';
  if (['png', 'jpg', 'jpeg', 'webp', 'gif', 'avif', 'svg'].includes(ext)) return 'image';
  if (['mp4', 'mov', 'webm', 'mkv', 'm4v'].includes(ext)) return 'video';
  if (['mp3', 'wav', 'm4a', 'ogg', 'flac', 'aac'].includes(ext)) return 'audio';
  if (['pdf', 'txt', 'md', 'csv', 'json', 'docx', 'xlsx', 'pptx'].includes(ext)) return 'document';
  return 'file';
}

function resolveUploadTarget(url: string): string {
  if (url.startsWith('http://') || url.startsWith('https://')) {
    return url;
  }
  return apiUrl(url);
}

const GATEWAY_SINGLE_UPLOAD_MAX_BYTES = 16 * 1024 * 1024;

export async function uploadSessionFile(
  sessionId: string,
  file: File,
  opts?: {
    onProgress?: (percent: number) => void;
    fetchImpl?: typeof fetch;
    signal?: AbortSignal;
    preferGatewayForward?: boolean;
  }
): Promise<UploadedMediaResult> {
  const doFetch = opts?.fetchImpl || fetch;
  const onProgress = opts?.onProgress;
  onProgress?.(2);

  // Uniform same-origin UI -> Gateway -> Storage streaming forward for files <= 16 MiB (zero CORS issues)
  const useGatewayForward =
    opts?.preferGatewayForward !== false && file.size > 0 && file.size <= GATEWAY_SINGLE_UPLOAD_MAX_BYTES;
  if (useGatewayForward) {
    const qs = new URLSearchParams({ filename: file.name || 'file.bin' });
    if (file.type) qs.set('mime_type', file.type);
    const forwardRes = await doFetch(
      apiUrl(`/api/v1/sessions/${encodeURIComponent(sessionId)}/media/upload?${qs.toString()}`),
      {
        method: 'POST',
        headers: { 'Content-Type': file.type || 'application/octet-stream' },
        body: file,
        signal: opts?.signal,
      }
    );
    if (forwardRes.ok) {
      const info = (await forwardRes.json()) as {
        media_id: string;
        bucket?: 'in' | 'out' | 'derived';
        filename?: string;
        size_bytes?: number;
        sha256?: string;
        url?: string;
        embed_url?: string;
      };
      onProgress?.(100);
      const kind = inferMediaKind(file.type, file.name);
      const localPreviewUrl =
        kind === 'image' && typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function'
          ? URL.createObjectURL(file)
          : undefined;
      return {
        attachmentInput: {
          media_id: info.media_id,
          filename: info.filename || file.name || 'file.bin',
          size_bytes: typeof info.size_bytes === 'number' ? info.size_bytes : file.size,
          sha256: String(info.sha256 || ''),
          mime_type: file.type || undefined,
          bucket: info.bucket || 'in',
        },
        preview: {
          media_id: info.media_id,
          session_id: sessionId,
          direction: 'input',
          bucket: info.bucket || 'in',
          filename: info.filename || file.name || 'file.bin',
          mime_type: file.type || 'application/octet-stream',
          kind,
          size_bytes: typeof info.size_bytes === 'number' ? info.size_bytes : file.size,
          sha256: String(info.sha256 || ''),
          local_preview_url: localPreviewUrl,
          thumb_url: localPreviewUrl || info.embed_url || info.url,
          url: localPreviewUrl || info.embed_url || info.url,
        },
      };
    }
    if (forwardRes.status !== 404 && forwardRes.status !== 405) {
      let detail = `Upload failed (${forwardRes.status})`;
      try {
        const err = (await forwardRes.json()) as { detail?: string };
        if (err.detail) detail = err.detail;
      } catch {
        // ignore
      }
      throw new Error(detail);
    }
  }

  // Large files (>16 MiB) or legacy fallback: stateless HMAC presigned upload
  const presignRes = await doFetch(apiUrl(`/api/v1/sessions/${encodeURIComponent(sessionId)}/media/presign`), {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      filename: file.name || 'file.bin',
      size_bytes: file.size,
      mime_type: file.type || undefined,
    }),
    signal: opts?.signal,
  });

  if (!presignRes.ok) {
    let detail = `Presign failed (${presignRes.status})`;
    try {
      const err = (await presignRes.json()) as { detail?: string };
      if (err.detail) detail = err.detail;
    } catch {
      // ignore
    }
    throw new Error(detail);
  }

  const presign = (await presignRes.json()) as PresignUploadResponse;
  const targetUrl = resolveUploadTarget(presign.upload_url);

  let sha256 = '';
  let sizeBytes = file.size;

  if (presign.mode === 'put' || presign.mode === 'local_put') {
    const putRes = await doFetch(targetUrl, {
      method: 'PUT',
      headers: {
        'Content-Type': file.type || 'application/octet-stream',
      },
      body: file,
      signal: opts?.signal,
    });
    if (!putRes.ok) {
      throw new Error(`Upload failed (${putRes.status})`);
    }
    try {
      const info = (await putRes.json()) as { sha256?: string; size_bytes?: number };
      sha256 = String(info.sha256 || '');
      if (typeof info.size_bytes === 'number') sizeBytes = info.size_bytes;
    } catch {
      // ignore
    }
    onProgress?.(100);
  } else {
    // Resumable chunked PATCH upload with automatic 409 offset recovery
    const chunkSize = Math.max(256 * 1024, presign.chunk_size || 4 * 1024 * 1024);
    let offset = 0;
    let retries = 0;

    while (offset < file.size) {
      const end = Math.min(file.size, offset + chunkSize);
      const slice = file.slice(offset, end);
      const patchRes = await doFetch(targetUrl, {
        method: 'PATCH',
        headers: {
          'Content-Type': 'application/octet-stream',
          'Upload-Offset': String(offset),
        },
        body: slice,
        signal: opts?.signal,
      });

      if (patchRes.status === 409 && retries < 3) {
        retries += 1;
        const serverOffset = Number(patchRes.headers.get('upload-offset'));
        if (Number.isFinite(serverOffset) && serverOffset >= 0 && serverOffset <= file.size) {
          offset = serverOffset;
          continue;
        }
        if (presign.head_url) {
          const headRes = await doFetch(resolveUploadTarget(presign.head_url), {
            method: 'HEAD',
            signal: opts?.signal,
          });
          const headOff = Number(headRes.headers.get('upload-offset'));
          if (Number.isFinite(headOff) && headOff >= 0 && headOff <= file.size) {
            offset = headOff;
            continue;
          }
        }
      }

      if (!patchRes.ok) {
        throw new Error(`Chunk upload failed at offset ${offset} (${patchRes.status})`);
      }
      retries = 0;
      const nextHeader = Number(patchRes.headers.get('upload-offset'));
      offset = Number.isFinite(nextHeader) && nextHeader >= end ? nextHeader : end;
      onProgress?.(Math.min(95, Math.max(5, Math.round((offset / Math.max(1, file.size)) * 95))));
    }

    if (!presign.complete_url) {
      throw new Error('Missing complete_url for chunked upload');
    }
    const compRes = await doFetch(resolveUploadTarget(presign.complete_url), {
      method: 'POST',
      signal: opts?.signal,
    });
    if (!compRes.ok) {
      throw new Error(`Upload finalize failed (${compRes.status})`);
    }
    const info = (await compRes.json()) as { sha256?: string; size_bytes?: number };
    sha256 = String(info.sha256 || '');
    if (typeof info.size_bytes === 'number') sizeBytes = info.size_bytes;
    onProgress?.(100);
  }

  const kind = inferMediaKind(file.type, file.name);
  const localPreviewUrl =
    kind === 'image' && typeof URL !== 'undefined' && typeof URL.createObjectURL === 'function'
      ? URL.createObjectURL(file)
      : undefined;

  return {
    attachmentInput: {
      media_id: presign.media_id,
      filename: presign.filename || file.name || 'file.bin',
      size_bytes: sizeBytes,
      sha256,
      mime_type: file.type || undefined,
      bucket: presign.bucket || 'in',
    },
    preview: {
      media_id: presign.media_id,
      session_id: sessionId,
      direction: 'input',
      bucket: presign.bucket || 'in',
      filename: presign.filename || file.name || 'file.bin',
      mime_type: file.type || 'application/octet-stream',
      kind,
      size_bytes: sizeBytes,
      sha256,
      local_preview_url: localPreviewUrl,
      thumb_url: localPreviewUrl,
      url: localPreviewUrl,
    },
  };
}
