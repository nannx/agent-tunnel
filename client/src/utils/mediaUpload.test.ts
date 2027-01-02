import { describe, expect, it } from 'vitest';
import { formatBytes, inferMediaKind, uploadSessionFile } from './mediaUpload';

describe('mediaUpload', () => {
  it('formats byte sizes and infers media kinds', () => {
    expect(formatBytes(512)).toBe('512 B');
    expect(formatBytes(2048)).toBe('2.0 KB');
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.0 MB');
    expect(inferMediaKind('image/png', 'plot.png')).toBe('image');
    expect(inferMediaKind('video/mp4', 'demo.mp4')).toBe('video');
    expect(inferMediaKind('audio/mpeg', 'voice.mp3')).toBe('audio');
    expect(inferMediaKind('application/pdf', 'spec.pdf')).toBe('document');
    expect(inferMediaKind('', 'archive.tar.gz')).toBe('file');
  });

  it('uploads small files via Gateway uniform streaming forward endpoint', async () => {
    const calls: Array<{ url: string; method: string }> = [];
    const mockFetch: typeof fetch = async (input, init) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      calls.push({ url, method });
      if (url.includes('/media/upload?')) {
        return new Response(
          JSON.stringify({
            media_id: 'med_fwd001',
            session_id: 'sess_1',
            bucket: 'in',
            filename: 'shot.png',
            size_bytes: 4,
            sha256: 'deadbeef',
            embed_url: '/s/sess_1/media/med_fwd001',
          }),
          { status: 201, headers: { 'Content-Type': 'application/json' } }
        );
      }
      return new Response('unexpected', { status: 500 });
    };

    const file = new File([new Uint8Array([1, 2, 3, 4])], 'shot.png', { type: 'image/png' });
    const progress: number[] = [];
    const res = await uploadSessionFile('sess_1', file, {
      fetchImpl: mockFetch,
      onProgress: (p) => progress.push(p),
    });

    expect(calls.map((c) => c.method)).toEqual(['POST']);
    expect(res.attachmentInput.media_id).toBe('med_fwd001');
    expect(res.attachmentInput.sha256).toBe('deadbeef');
    expect(progress[progress.length - 1]).toBe(100);
  });

  it('uploads large files via resumable PATCH and recovers from 409 offset mismatch', async () => {
    let serverOffset = 0;
    let forcedConflict = false;
    const mockFetch: typeof fetch = async (input, init) => {
      const url = String(input);
      const method = (init?.method || 'GET').toUpperCase();
      if (url.endsWith('/media/presign')) {
        return new Response(
          JSON.stringify({
            media_id: 'med_vid001',
            session_id: 'sess_1',
            bucket: 'in',
            filename: 'clip.mp4',
            mode: 'chunked',
            upload_url: 'https://storage.local/v1/uploads/sess_1/in/med_vid001?sig=p',
            head_url: 'https://storage.local/v1/uploads/sess_1/in/med_vid001?sig=h',
            complete_url: 'https://storage.local/v1/uploads/sess_1/in/med_vid001/complete?sig=c',
            chunk_size: 256 * 1024,
            max_bytes: 1024 * 1024,
            exp: 2000000000,
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }
      if (method === 'PATCH') {
        const off = Number((init?.headers as Record<string, string>)['Upload-Offset']);
        const bodyBlob = init?.body as Blob;
        if (!forcedConflict && off === 256 * 1024) {
          forcedConflict = true;
          return new Response('', { status: 409, headers: { 'Upload-Offset': String(serverOffset) } });
        }
        expect(off).toBe(serverOffset);
        serverOffset += bodyBlob.size;
        return new Response(null, { status: 204, headers: { 'Upload-Offset': String(serverOffset) } });
      }
      if (method === 'POST' && url.includes('/complete')) {
        return new Response(
          JSON.stringify({ media_id: 'med_vid001', size_bytes: serverOffset, sha256: 'cafebabe' }),
          { status: 201, headers: { 'Content-Type': 'application/json' } }
        );
      }
      return new Response('unexpected', { status: 500 });
    };

    const bigBytes = new Uint8Array(600 * 1024);
    const file = new File([bigBytes], 'clip.mp4', { type: 'video/mp4' });
    const res = await uploadSessionFile('sess_1', file, {
      fetchImpl: mockFetch,
      preferGatewayForward: false,
    });
    expect(res.attachmentInput.media_id).toBe('med_vid001');
    expect(res.attachmentInput.size_bytes).toBe(600 * 1024);
    expect(res.attachmentInput.sha256).toBe('cafebabe');
  });
});
