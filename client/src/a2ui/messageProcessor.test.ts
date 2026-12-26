import { describe, expect, it } from 'vitest';
import { A2uiMessageProcessor, resolvePointer } from './messageProcessor';

describe('A2uiMessageProcessor (Two-Speed Hydration)', () => {
  it('applies Pass 1 deterministic surfaceUpdate and Pass 2 async Slot 0 dataModelUpdate', () => {
    const proc = new A2uiMessageProcessor();

    // Pass 1 (0ms): createSurface + adjacency list + deterministic data
    proc.processMessages([
      {
        createSurface: {
          surfaceId: 'surface_sess_1',
          catalogId: 'agent-tunnel/basic/v1',
          rootId: 'root_feed',
        },
      },
      {
        updateComponents: {
          surfaceId: 'surface_sess_1',
          components: [
            { id: 'root_feed', component: { Column: { children: { explicitList: ['feed_cards'] } } } },
            { id: 'feed_cards', component: { Column: { children: { explicitList: [] } } } },
          ],
        },
      },
      {
        updateComponents: {
          surfaceId: 'surface_sess_1',
          appendTo: 'feed_cards',
          components: [
            {
              id: 'gate_1',
              component: {
                ApprovalGateCard: {
                  command: { path: '/cards/gate_1/command' },
                  riskNote: { path: '/cards/gate_1/riskNote' },
                },
              },
            },
          ],
        },
      },
      {
        updateDataModel: {
          surfaceId: 'surface_sess_1',
          path: '/cards/gate_1',
          value: { command: 'git push origin main', riskNote: 'Evaluating...' },
        },
      },
    ]);

    let surface = proc.getSurface('surface_sess_1');
    expect(surface).toBeDefined();
    expect(resolvePointer(surface!.dataModel, '/cards/gate_1/command')).toBe('git push origin main');
    expect(resolvePointer(surface!.dataModel, '/cards/gate_1/riskNote')).toBe('Evaluating...');

    // Pass 2 (~120ms): Slot 0 updates ONLY riskNote while preserving exact deterministic command
    proc.processMessages([
      {
        updateDataModel: {
          surfaceId: 'surface_sess_1',
          path: '/cards/gate_1/riskNote',
          value: 'Pushes commits to remote main branch.',
        },
      },
    ]);

    surface = proc.getSurface('surface_sess_1');
    expect(resolvePointer(surface!.dataModel, '/cards/gate_1/command')).toBe('git push origin main');
    expect(resolvePointer(surface!.dataModel, '/cards/gate_1/riskNote')).toBe(
      'Pushes commits to remote main branch.'
    );
  });
});
