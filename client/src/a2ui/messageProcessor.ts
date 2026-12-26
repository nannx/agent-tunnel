/**
 * Google A2UI (v0.9 / v1.0) MessageProcessor implementing flat adjacency-list
 * component surfaces (`createSurface`, `updateComponents`, `deleteSurface`)
 * decoupled from JSON-Pointer bound state (`updateDataModel`).
 */

import type { A2uiComponentNode, A2uiMessage } from '../types';

export interface SurfaceState {
  surfaceId: string;
  catalogId: string;
  rootId: string;
  components: Record<string, A2uiComponentNode>;
  dataModel: Record<string, unknown>;
}

function unescapePointerToken(token: string): string {
  return token.replace(/~1/g, '/').replace(/~0/g, '~');
}

export function resolvePointer(root: unknown, pointer: string): unknown {
  if (!pointer || pointer === '/') return root;
  const parts = pointer
    .replace(/^\//, '')
    .split('/')
    .map(unescapePointerToken);
  let cur: unknown = root;
  for (const part of parts) {
    if (cur == null || typeof cur !== 'object') return undefined;
    cur = (cur as Record<string, unknown>)[part];
  }
  return cur;
}

export function setPointer(
  root: Record<string, unknown>,
  pointer: string,
  value: unknown
): Record<string, unknown> {
  if (!pointer || pointer === '/') {
    return typeof value === 'object' && value !== null
      ? { ...(value as Record<string, unknown>) }
      : {};
  }
  const parts = pointer
    .replace(/^\//, '')
    .split('/')
    .map(unescapePointerToken);
  const clone: Record<string, unknown> = { ...root };
  let cur: Record<string, unknown> = clone;
  for (let i = 0; i < parts.length - 1; i++) {
    const key = parts[i];
    const existing = cur[key];
    const nextObj =
      existing && typeof existing === 'object' && !Array.isArray(existing)
        ? { ...(existing as Record<string, unknown>) }
        : {};
    cur[key] = nextObj;
    cur = nextObj;
  }
  cur[parts[parts.length - 1]] = value;
  return clone;
}

export function resolvePropValue(prop: unknown, dataModel: Record<string, unknown>): unknown {
  if (
    prop &&
    typeof prop === 'object' &&
    !Array.isArray(prop) &&
    'path' in (prop as Record<string, unknown>) &&
    typeof (prop as Record<string, unknown>).path === 'string'
  ) {
    return resolvePointer(dataModel, (prop as { path: string }).path);
  }
  return prop;
}

export class A2uiMessageProcessor {
  private surfaces: Map<string, SurfaceState> = new Map();

  getSurface(surfaceId: string): SurfaceState | undefined {
    return this.surfaces.get(surfaceId);
  }

  getAllSurfaces(): Record<string, SurfaceState> {
    const out: Record<string, SurfaceState> = {};
    for (const [k, v] of this.surfaces.entries()) {
      out[k] = v;
    }
    return out;
  }

  processMessages(messages: A2uiMessage[]): void {
    for (const msg of messages) {
      if (msg.createSurface) {
        const { surfaceId, catalogId, rootId } = msg.createSurface;
        this.surfaces.set(surfaceId, {
          surfaceId,
          catalogId,
          rootId,
          components: {},
          dataModel: {},
        });
      }

      if (msg.deleteSurface) {
        this.surfaces.delete(msg.deleteSurface.surfaceId);
      }

      if (msg.updateComponents) {
        const { surfaceId, appendTo, components } = msg.updateComponents;
        let surface = this.surfaces.get(surfaceId);
        if (!surface) {
          surface = {
            surfaceId,
            catalogId: 'agent-tunnel/basic/v1',
            rootId: 'root_feed',
            components: {},
            dataModel: {},
          };
          this.surfaces.set(surfaceId, surface);
        }
        const nextComponents = { ...surface.components };
        const addedIds: string[] = [];
        for (const node of components) {
          const isNew = !(node.id in nextComponents);
          nextComponents[node.id] = node;
          if (isNew) addedIds.push(node.id);
        }

        if (appendTo && addedIds.length > 0 && nextComponents[appendTo]) {
          const container = nextComponents[appendTo];
          const compType = Object.keys(container.component)[0];
          const compProps = { ...(container.component[compType] || {}) };
          const childrenObj = (compProps.children as { explicitList?: string[] }) || {};
          const prevList = Array.isArray(childrenObj.explicitList) ? childrenObj.explicitList : [];
          const nextList = [...prevList];
          for (const cid of addedIds) {
            if (!nextList.includes(cid)) nextList.push(cid);
          }
          nextComponents[appendTo] = {
            ...container,
            component: {
              [compType]: {
                ...compProps,
                children: { explicitList: nextList },
              },
            },
          };
        }

        this.surfaces.set(surfaceId, { ...surface, components: nextComponents });
      }

      if (msg.updateDataModel) {
        const { surfaceId, path = '/', value } = msg.updateDataModel;
        const surface = this.surfaces.get(surfaceId);
        if (!surface) continue;
        const nextData = setPointer(surface.dataModel, path, value);
        this.surfaces.set(surfaceId, { ...surface, dataModel: nextData });
      }
    }
  }
}
