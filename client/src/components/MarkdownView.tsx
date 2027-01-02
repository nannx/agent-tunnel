import React from 'react';
import { apiUrl } from '../config';

function resolveMarkdownHref(href: string): string {
  if (/^https?:\/\//i.test(href)) return href;
  if (href.startsWith('/')) return apiUrl(href);
  return href;
}

function renderInline(text: string): React.ReactNode[] {
  const nodes: React.ReactNode[] = [];
  const tokenRe =
    /(`[^`]+`|\*\*\*[^*]+\*\*\*|\*\*(?:(?!\*\*).)+\*\*|\*[^*\n]+\*|!\[([^\]]*)\]\((https?:\/\/[^)\s]+|\/[^)\s]*)\)|\[([^\]]+)\]\((https?:\/\/[^)\s]+|\/[^)\s]*)\)|!?\[([^\]]+)\]\(file:\/\/[^)\s]+\))/g;
  let lastIdx = 0;
  let match: RegExpExecArray | null;
  let key = 0;

  while ((match = tokenRe.exec(text)) !== null) {
    if (match.index > lastIdx) {
      nodes.push(text.slice(lastIdx, match.index));
    }
    const tok = match[0];
    if (tok.startsWith('`') && tok.endsWith('`')) {
      nodes.push(
        <code
          key={key++}
          className="px-1.5 py-0.5 rounded bg-slate-950 border border-slate-800 text-indigo-200 font-mono text-[0.82em]"
        >
          {tok.slice(1, -1)}
        </code>
      );
    } else if (tok.startsWith('***') && tok.endsWith('***')) {
      nodes.push(
        <strong key={key++} className="font-semibold italic text-slate-50">
          {tok.slice(3, -3)}
        </strong>
      );
    } else if (tok.startsWith('**') && tok.endsWith('**')) {
      nodes.push(
        <strong key={key++} className="font-semibold text-slate-50">
          {renderInline(tok.slice(2, -2))}
        </strong>
      );
    } else if (tok.startsWith('*') && tok.endsWith('*')) {
      nodes.push(
        <em key={key++} className="italic text-slate-200">
          {tok.slice(1, -1)}
        </em>
      );
    } else if (tok.startsWith('![') && match[3]) {
      const imgUrl = resolveMarkdownHref(match[3]);
      const alt = match[2] || 'image';
      nodes.push(
        <a
          key={key++}
          href={imgUrl}
          target="_blank"
          rel="noreferrer"
          className="inline-block my-1.5"
        >
          <img
            src={imgUrl}
            alt={alt}
            loading="lazy"
            className="max-w-full max-h-72 rounded-xl border border-slate-800 object-contain"
          />
        </a>
      );
    } else if (match[4] && match[5]) {
      const href = resolveMarkdownHref(match[5]);
      nodes.push(
        <a
          key={key++}
          href={href}
          target="_blank"
          rel="noreferrer"
          className="text-indigo-400 underline underline-offset-2 hover:text-indigo-300 break-all"
        >
          {match[4]}
        </a>
      );
    } else if (match[6]) {
      // Never expose raw desktop `file:///` paths in the web/mobile UI — render cleanly as a code badge
      nodes.push(
        <code
          key={key++}
          className="px-1.5 py-0.5 rounded bg-slate-950 border border-slate-800 text-slate-200 font-mono text-[0.82em]"
        >
          {match[6]}
        </code>
      );
    } else {
      nodes.push(tok);
    }
    lastIdx = match.index + tok.length;
  }
  if (lastIdx < text.length) {
    nodes.push(text.slice(lastIdx));
  }
  return nodes;
}

export function MarkdownView({ content }: { content: string }) {
  const lines = content.replace(/\r\n/g, '\n').split('\n');
  const blocks: React.ReactNode[] = [];
  let i = 0;
  let key = 0;

  while (i < lines.length) {
    const line = lines[i];

    // Fenced code block
    if (line.trim().startsWith('```')) {
      const lang = line.trim().slice(3).trim();
      const codeLines: string[] = [];
      i++;
      while (i < lines.length && !lines[i].trim().startsWith('```')) {
        codeLines.push(lines[i]);
        i++;
      }
      if (i < lines.length) i++;
      blocks.push(
        <div key={key++} className="my-2 rounded-xl border border-slate-800 bg-slate-950 overflow-hidden">
          {lang && (
            <div className="px-3 py-1 bg-slate-900/80 border-b border-slate-800 text-[11px] font-mono text-slate-400">
              {lang}
            </div>
          )}
          <pre className="p-3 text-xs font-mono text-slate-200 overflow-x-auto leading-relaxed">
            <code>{codeLines.join('\n')}</code>
          </pre>
        </div>
      );
      continue;
    }

    // Blank line
    if (!line.trim()) {
      i++;
      continue;
    }

    // Headings
    const hMatch = line.match(/^(#{1,4})\s+(.+)$/);
    if (hMatch) {
      const level = hMatch[1].length;
      const cls =
        level === 1
          ? 'text-base font-bold text-slate-50 mt-3 mb-1.5'
          : level === 2
            ? 'text-sm font-bold text-slate-100 mt-3 mb-1'
            : 'text-xs font-bold uppercase tracking-wide text-indigo-300 mt-2.5 mb-1';
      blocks.push(
        <div key={key++} className={cls}>
          {renderInline(hMatch[2].trim())}
        </div>
      );
      i++;
      continue;
    }

    // Markdown pipe table
    if (
      line.trim().startsWith('|') &&
      i + 1 < lines.length &&
      /^[\|\s:\-]+$/.test(lines[i + 1].trim())
    ) {
      const headers = line
        .trim()
        .replace(/^\|/, '')
        .replace(/\|$/, '')
        .split('|')
        .map((c) => c.trim());
      i += 2;
      const rows: string[][] = [];
      while (i < lines.length && lines[i].trim().startsWith('|')) {
        rows.push(
          lines[i]
            .trim()
            .replace(/^\|/, '')
            .replace(/\|$/, '')
            .split('|')
            .map((c) => c.trim())
        );
        i++;
      }
      blocks.push(
        <div key={key++} className="my-2 max-w-full overflow-x-auto rounded-xl border border-slate-800">
          <table className="w-full text-xs text-left border-collapse">
            <thead className="bg-slate-950 text-slate-400">
              <tr>
                {headers.map((h, idx) => (
                  <th key={idx} className="px-2.5 py-2 font-semibold border-b border-slate-800">
                    {renderInline(h)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/80">
              {rows.map((r, rIdx) => (
                <tr key={rIdx} className="bg-slate-900/40">
                  {headers.map((_, cIdx) => (
                    <td key={cIdx} className="px-2.5 py-2 text-slate-200 align-top">
                      {renderInline(r[cIdx] || '')}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      );
      continue;
    }

    // Blockquote
    if (line.trim().startsWith('>')) {
      const quoteLines: string[] = [];
      while (i < lines.length && lines[i].trim().startsWith('>')) {
        quoteLines.push(lines[i].trim().replace(/^>\s?/, ''));
        i++;
      }
      blocks.push(
        <blockquote
          key={key++}
          className="my-2 pl-3 border-l-2 border-indigo-500/60 text-xs text-slate-300 space-y-1"
        >
          {quoteLines.map((ql, idx) => (
            <p key={idx}>{renderInline(ql)}</p>
          ))}
        </blockquote>
      );
      continue;
    }

    // Unordered or ordered list (preserving nested sub-bullets & numbered continuity across blank lines)
    if (/^\s*([-*+]|\d+\.)\s+/.test(line)) {
      const topMatch = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
      const baseIndent = topMatch ? topMatch[1].length : 0;
      const isOrdered = Boolean(topMatch && /^\d+\.$/.test(topMatch[2]));
      const startNum =
        isOrdered && topMatch ? Math.max(1, parseInt(topMatch[2], 10) || 1) : 1;

      interface ListItem {
        text: string;
        children: string[];
      }
      const items: ListItem[] = [];

      while (i < lines.length) {
        const cur = lines[i];
        if (!cur.trim()) {
          // Peek ahead: keep list alive if next non-empty line continues same list type
          let peek = i + 1;
          while (peek < lines.length && !lines[peek].trim()) peek++;
          if (peek < lines.length) {
            const pm = lines[peek].match(/^(\s*)([-*+]|\d+\.)\s+/);
            if (pm) {
              const pOrdered = /^\d+\.$/.test(pm[2]);
              if (pm[1].length > baseIndent || pOrdered === isOrdered) {
                i = peek;
                continue;
              }
            }
          }
          break;
        }
        const m = cur.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        if (!m) break;
        const indent = m[1].length;
        const curOrdered = /^\d+\.$/.test(m[2]);
        if (indent > baseIndent && items.length > 0) {
          items[items.length - 1].children.push(m[3]);
          i++;
          continue;
        }
        if (curOrdered !== isOrdered && indent <= baseIndent) {
          break;
        }
        items.push({ text: m[3], children: [] });
        i++;
      }

      const Tag = isOrdered ? 'ol' : 'ul';
      blocks.push(
        <Tag
          key={key++}
          start={isOrdered ? startNum : undefined}
          className={`my-1.5 pl-5 space-y-1.5 text-sm text-slate-200 leading-relaxed ${
            isOrdered ? 'list-decimal' : 'list-disc'
          }`}
        >
          {items.map((it, idx) => (
            <li key={idx}>
              <div>{renderInline(it.text)}</div>
              {it.children.length > 0 && (
                <ul className="mt-1 pl-4 list-disc space-y-1 text-[13px] text-slate-300">
                  {it.children.map((sub, sIdx) => (
                    <li key={sIdx}>{renderInline(sub)}</li>
                  ))}
                </ul>
              )}
            </li>
          ))}
        </Tag>
      );
      continue;
    }

    // Horizontal rule
    if (/^\s*([-*_]){3,}\s*$/.test(line)) {
      blocks.push(<hr key={key++} className="my-2.5 border-slate-800" />);
      i++;
      continue;
    }

    // Normal paragraph (merge consecutive plain lines)
    const para: string[] = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !lines[i].trim().startsWith('```') &&
      !lines[i].trim().startsWith('>') &&
      !/^(#{1,4})\s+/.test(lines[i]) &&
      !/^\s*([-*+]|\d+\.)\s+/.test(lines[i])
    ) {
      para.push(lines[i]);
      i++;
    }
    blocks.push(
      <p key={key++} className="text-sm text-slate-200 leading-relaxed break-words">
        {renderInline(para.join(' '))}
      </p>
    );
  }

  return <div className="space-y-1.5">{blocks}</div>;
}
