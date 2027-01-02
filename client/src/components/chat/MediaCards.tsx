import { useEffect, useState } from 'react';
import { apiUrl } from '../../config';
import type { MediaAttachment } from '../../types';
import { formatBytes, inferMediaKind } from '../../utils/mediaUpload';

function resolveMediaHref(url?: string): string | undefined {
  if (!url) return undefined;
  if (url.startsWith('http://') || url.startsWith('https://') || url.startsWith('blob:') || url.startsWith('data:')) {
    return url;
  }
  return apiUrl(url);
}

function isPdfAttachment(item: MediaAttachment): boolean {
  const mime = (item.mime_type || '').split(';')[0].trim().toLowerCase();
  return mime === 'application/pdf' || item.filename.toLowerCase().endsWith('.pdf');
}

export function MediaLightbox({
  item,
  onClose,
}: {
  item: MediaAttachment | null;
  onClose: () => void;
}) {
  useEffect(() => {
    if (!item) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [item, onClose]);

  if (!item) return null;
  const isPdf = isPdfAttachment(item);
  const inlineSrc = resolveMediaHref(item.url || item.embed_url);
  const fullSrc = resolveMediaHref(item.url || item.thumb_url);
  const dlHref = resolveMediaHref(item.download_url || item.url);
  const pageCount =
    typeof item.meta?.page_count === 'number' && item.meta.page_count > 0
      ? `${item.meta.page_count} ${item.meta.page_count === 1 ? 'page' : 'pages'}`
      : '';

  return (
    <div
      className="fixed inset-0 z-50 bg-slate-950/92 backdrop-blur-sm flex flex-col p-3 sm:p-4"
      onClick={onClose}
    >
      <div
        className="flex items-center justify-between gap-2 pb-3 text-xs text-slate-200"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="min-w-0">
          <div className="font-semibold truncate">{item.filename}</div>
          <div className="text-[11px] text-slate-400">
            {isPdf ? 'PDF document' : item.mime_type || 'image'}
            {pageCount ? ` · ${pageCount}` : ''}
            {item.size_bytes ? ` · ${formatBytes(item.size_bytes)}` : ''}
          </div>
        </div>
        <div className="flex items-center gap-2 shrink-0">
          {isPdf && inlineSrc && (
            <a
              href={inlineSrc}
              target="_blank"
              rel="noreferrer"
              className="min-h-[36px] px-3 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-slate-100 font-semibold inline-flex items-center"
            >
              Open Tab
            </a>
          )}
          {dlHref && (
            <a
              href={dlHref}
              download={item.filename}
              target="_blank"
              rel="noreferrer"
              className="min-h-[36px] px-3 rounded-xl bg-indigo-600 hover:bg-indigo-500 text-white font-semibold inline-flex items-center"
            >
              Download
            </a>
          )}
          <button
            type="button"
            onClick={onClose}
            className="min-h-[36px] px-3 rounded-xl bg-slate-800 hover:bg-slate-700 text-slate-100 font-semibold"
          >
            Close
          </button>
        </div>
      </div>
      <div
        className="flex-1 min-h-0 flex items-center justify-center overflow-auto"
        onClick={(e) => e.stopPropagation()}
      >
        {isPdf && inlineSrc ? (
          <iframe
            src={inlineSrc}
            title={item.filename}
            className="w-full h-full max-w-5xl rounded-xl border border-slate-700 bg-white shadow-2xl"
          />
        ) : (
          fullSrc && (
            <img
              src={fullSrc}
              alt={item.filename}
              className="max-w-full max-h-full object-contain rounded-xl border border-slate-800 shadow-2xl"
            />
          )
        )}
      </div>
      {item.caption && (
        <div className="pt-3 text-center text-xs text-slate-300">{item.caption}</div>
      )}
    </div>
  );
}

export function MediaAttachmentsGrid({
  items,
  tone = 'dark',
}: {
  items: MediaAttachment[];
  tone?: 'dark' | 'user';
}) {
  const [lightbox, setLightbox] = useState<MediaAttachment | null>(null);
  if (!items || items.length === 0) return null;

  const images = items.filter((it) => {
    const kind = it.kind || inferMediaKind(it.mime_type, it.filename);
    return kind === 'image' && it.mime_type !== 'image/svg+xml' && (it.thumb_url || it.url);
  });
  const others = items.filter((it) => !images.includes(it));

  return (
    <div className="space-y-2 pt-1">
      {images.length > 0 && (
        <div
          className={`grid gap-1.5 ${
            images.length === 1 ? 'grid-cols-1 max-w-sm' : 'grid-cols-2 max-w-md'
          }`}
        >
          {images.map((img) => {
            const thumb = resolveMediaHref(img.thumb_url || img.url);
            return (
              <button
                key={img.media_id}
                type="button"
                onClick={() => setLightbox(img)}
                className="group relative overflow-hidden rounded-xl border border-slate-700/70 bg-slate-950/60 text-left"
              >
                {thumb && (
                  <img
                    src={thumb}
                    alt={img.filename}
                    loading="lazy"
                    className="w-full max-h-64 object-cover group-hover:scale-[1.02] transition"
                  />
                )}
                <div className="px-2 py-1 text-[10px] text-slate-200 bg-slate-950/75 truncate flex items-center justify-between gap-2">
                  <span className="truncate">{img.filename}</span>
                  {img.size_bytes ? (
                    <span className="text-slate-400 shrink-0">{formatBytes(img.size_bytes)}</span>
                  ) : null}
                </div>
              </button>
            );
          })}
        </div>
      )}

      {others.map((it) => {
        const kind = it.kind || inferMediaKind(it.mime_type, it.filename);
        const src = resolveMediaHref(it.url);
        const poster = resolveMediaHref(it.poster_url);
        const dlHref = resolveMediaHref(it.download_url || it.url);
        const duration =
          typeof it.meta?.duration_sec === 'number' ? `${it.meta.duration_sec.toFixed(1)}s` : '';

        if (kind === 'video' && src) {
          return (
            <div
              key={it.media_id}
              className="rounded-xl border border-slate-700/80 bg-slate-950/80 overflow-hidden max-w-md"
            >
              <video
                controls
                playsInline
                preload="metadata"
                poster={poster}
                src={src}
                className="w-full max-h-72 bg-black"
              />
              <div className="px-2.5 py-1.5 flex items-center justify-between gap-2 text-[11px] text-slate-300">
                <span className="truncate font-medium">
                  🎬 {it.filename}
                  {duration ? ` · ${duration}` : ''}
                </span>
                <div className="flex items-center gap-2 shrink-0">
                  {it.size_bytes ? (
                    <span className="text-slate-400">{formatBytes(it.size_bytes)}</span>
                  ) : null}
                  {dlHref && (
                    <a
                      href={dlHref}
                      download={it.filename}
                      target="_blank"
                      rel="noreferrer"
                      className="text-indigo-300 hover:underline font-semibold"
                    >
                      Save
                    </a>
                  )}
                </div>
              </div>
            </div>
          );
        }

        if (kind === 'audio' && src) {
          return (
            <div
              key={it.media_id}
              className="rounded-xl border border-slate-700/80 bg-slate-950/70 p-2.5 space-y-1.5 max-w-md"
            >
              <div className="flex items-center justify-between gap-2 text-xs text-slate-200">
                <span className="truncate font-medium">🎵 {it.filename}</span>
                {dlHref && (
                  <a
                    href={dlHref}
                    download={it.filename}
                    target="_blank"
                    rel="noreferrer"
                    className="text-[11px] text-indigo-300 hover:underline shrink-0"
                  >
                    Download
                  </a>
                )}
              </div>
              <audio controls preload="metadata" src={src} className="w-full h-9" />
            </div>
          );
        }

        if (isPdfAttachment(it) && (src || it.thumb_url || it.embed_url)) {
          const inlineHref = resolveMediaHref(it.url || it.embed_url);
          const thumbHref = resolveMediaHref(it.thumb_url);
          const pageCount =
            typeof it.meta?.page_count === 'number' && it.meta.page_count > 0
              ? `${it.meta.page_count} ${it.meta.page_count === 1 ? 'page' : 'pages'}`
              : '';
          return (
            <div
              key={it.media_id}
              className={`rounded-xl border overflow-hidden max-w-md ${
                tone === 'user'
                  ? 'border-indigo-300/40 bg-indigo-950/45 text-white'
                  : 'border-slate-700/80 bg-slate-950/85 text-slate-200'
              }`}
            >
              {thumbHref ? (
                <button
                  type="button"
                  onClick={() => setLightbox(it)}
                  className="group relative block w-full bg-slate-900/90 border-b border-slate-800/80 overflow-hidden text-left"
                >
                  <img
                    src={thumbHref}
                    alt={`${it.filename} preview`}
                    loading="lazy"
                    className="w-full max-h-80 object-contain bg-white group-hover:scale-[1.01] transition"
                  />
                  <span className="absolute bottom-2 right-2 px-2 py-0.5 rounded-md bg-slate-950/85 border border-slate-700/80 text-[10px] font-semibold text-slate-100">
                    Tap to preview PDF
                  </span>
                </button>
              ) : inlineHref ? (
                <div className="relative w-full h-72 bg-white border-b border-slate-800/80 overflow-hidden">
                  <iframe
                    src={`${inlineHref}#toolbar=0&navpanes=0&view=FitH`}
                    title={it.filename}
                    loading="lazy"
                    className="w-full h-full border-0 bg-white"
                  />
                </div>
              ) : null}
              <div className="px-3 py-2 flex items-center justify-between gap-2 text-xs">
                <div className="flex items-center gap-2 min-w-0">
                  <span className="text-base shrink-0">📄</span>
                  <div className="min-w-0">
                    <div className="font-medium truncate">{it.filename}</div>
                    <div className="text-[11px] opacity-75 truncate">
                      PDF{pageCount ? ` · ${pageCount}` : ''}
                      {it.size_bytes ? ` · ${formatBytes(it.size_bytes)}` : ''}
                    </div>
                  </div>
                </div>
                <div className="flex items-center gap-1.5 shrink-0">
                  {inlineHref && (
                    <button
                      type="button"
                      onClick={() => setLightbox(it)}
                      className="px-2.5 py-1 rounded-lg bg-indigo-600/35 border border-indigo-400/55 hover:bg-indigo-600/55 text-[11px] font-semibold"
                    >
                      Preview
                    </button>
                  )}
                  {inlineHref && (
                    <a
                      href={inlineHref}
                      target="_blank"
                      rel="noreferrer"
                      className="px-2 py-1 rounded-lg bg-slate-800/80 border border-slate-700 hover:bg-slate-700 text-[11px] font-medium"
                    >
                      Open
                    </a>
                  )}
                  {dlHref && (
                    <a
                      href={dlHref}
                      download={it.filename}
                      target="_blank"
                      rel="noreferrer"
                      className="px-2 py-1 rounded-lg bg-slate-800/80 border border-slate-700 hover:bg-slate-700 text-[11px] font-medium"
                    >
                      Save
                    </a>
                  )}
                </div>
              </div>
            </div>
          );
        }

        const icon = kind === 'document' ? '📄' : kind === 'video' ? '🎬' : '📎';
        const openHref = resolveMediaHref(it.url || it.embed_url);
        return (
          <div
            key={it.media_id}
            className={`rounded-xl border px-3 py-2 flex items-center justify-between gap-2.5 text-xs ${
              tone === 'user'
                ? 'border-indigo-300/35 bg-indigo-950/35 text-white'
                : 'border-slate-700/80 bg-slate-950/75 text-slate-200'
            }`}
          >
            <div className="flex items-center gap-2 min-w-0">
              <span className="text-base shrink-0">{icon}</span>
              <div className="min-w-0">
                <div className="font-medium truncate">{it.filename}</div>
                <div className="text-[11px] opacity-75 truncate">
                  {it.mime_type || 'file'}
                  {it.size_bytes ? ` · ${formatBytes(it.size_bytes)}` : ''}
                </div>
              </div>
            </div>
            <div className="flex items-center gap-1.5 shrink-0">
              {openHref && (
                <a
                  href={openHref}
                  target="_blank"
                  rel="noreferrer"
                  className="px-2.5 py-1 rounded-lg bg-indigo-600/30 border border-indigo-400/50 hover:bg-indigo-600/50 text-[11px] font-semibold"
                >
                  Open
                </a>
              )}
              {dlHref && (
                <a
                  href={dlHref}
                  download={it.filename}
                  target="_blank"
                  rel="noreferrer"
                  className="px-2 py-1 rounded-lg bg-slate-800/80 border border-slate-700 hover:bg-slate-700 text-[11px] font-medium"
                >
                  Save
                </a>
              )}
            </div>
          </div>
        );
      })}

      <MediaLightbox item={lightbox} onClose={() => setLightbox(null)} />
    </div>
  );
}

export function SessionMediaDrawer({
  sessionId,
  open,
  onClose,
}: {
  sessionId: string;
  open: boolean;
  onClose: () => void;
}) {
  const [items, setItems] = useState<MediaAttachment[]>([]);
  const [loading, setLoading] = useState(false);
  const [filter, setFilter] = useState<'all' | 'input' | 'output'>('all');

  useEffect(() => {
    if (!open) return;
    let cancelled = false;
    setLoading(true);
    fetch(apiUrl(`/api/v1/sessions/${encodeURIComponent(sessionId)}/media`))
      .then((r) => (r.ok ? r.json() : { items: [] }))
      .then((data: { items?: MediaAttachment[] }) => {
        if (!cancelled) setItems(Array.isArray(data.items) ? data.items : []);
      })
      .catch(() => {
        if (!cancelled) setItems([]);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [open, sessionId]);

  if (!open) return null;

  const filtered =
    filter === 'all' ? items : items.filter((it) => (it.direction || 'input') === filter);

  return (
    <div className="fixed inset-0 z-50 bg-slate-950/70 backdrop-blur-xs flex justify-end" onClick={onClose}>
      <div
        className="w-full max-w-md h-full bg-slate-950 border-l border-slate-800 flex flex-col shadow-2xl"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="px-4 py-3 border-b border-slate-800 flex items-center justify-between">
          <div>
            <h2 className="text-sm font-bold text-slate-100">Session Media &amp; Files</h2>
            <p className="text-[11px] text-slate-400">{items.length} item(s) in this session</p>
          </div>
          <button
            type="button"
            onClick={onClose}
            className="min-h-[34px] px-3 rounded-xl bg-slate-900 border border-slate-700 text-xs text-slate-200"
          >
            Close
          </button>
        </div>

        <div className="px-4 py-2 border-b border-slate-800/80 flex items-center gap-1.5 text-xs">
          {(['all', 'input', 'output'] as const).map((tab) => (
            <button
              key={tab}
              type="button"
              onClick={() => setFilter(tab)}
              className={`px-2.5 py-1 rounded-lg border font-medium capitalize ${
                filter === tab
                  ? 'bg-indigo-600 text-white border-indigo-500'
                  : 'bg-slate-900 text-slate-300 border-slate-800'
              }`}
            >
              {tab}
            </button>
          ))}
        </div>

        <div className="flex-1 overflow-y-auto p-4 space-y-3">
          {loading ? (
            <div className="text-xs text-slate-400 text-center py-8">Loading media…</div>
          ) : filtered.length === 0 ? (
            <div className="text-xs text-slate-400 text-center py-8">
              No {filter === 'all' ? '' : `${filter} `}media files in this session yet.
            </div>
          ) : (
            <MediaAttachmentsGrid items={filtered} />
          )}
        </div>
      </div>
    </div>
  );
}
