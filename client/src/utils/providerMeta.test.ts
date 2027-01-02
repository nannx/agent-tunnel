import { describe, expect, it } from 'vitest';
import type { ProviderDescriptor } from '../types';
import { defaultAgentOption, localAgentMeta, localProviderLabel } from './providerMeta';

const dsh = (over: Partial<ProviderDescriptor> = {}): ProviderDescriptor => ({
  id: 'dsh',
  display_name: 'DeepSeek Harness',
  local_gpu: true,
  requires_llm: true,
  available: true,
  ...over,
});

const opencode = (over: Partial<ProviderDescriptor> = {}): ProviderDescriptor => ({
  id: 'opencode',
  display_name: 'OpenCode',
  local_gpu: true,
  requires_llm: true,
  available: true,
  ...over,
});

describe('defaultAgentOption (local-GPU)', () => {
  it('uses server-advertised default_agent_id instead of a hard-coded name', () => {
    expect(defaultAgentOption(opencode({ default_agent_id: 'glimmer' }))).toMatchObject({
      baseId: 'glimmer',
      label: '+ glimmer',
      role: 'local_worker',
    });
    expect(defaultAgentOption(opencode({ default_agent_id: 'qwen4' }))).toMatchObject({
      baseId: 'qwen4',
      label: '+ qwen4',
    });
  });

  it('falls back to the provider id when an old server omits default_agent_id', () => {
    expect(defaultAgentOption(opencode())).toMatchObject({ baseId: 'opencode', label: '+ opencode' });
  });
});

describe('localAgentMeta', () => {
  it('reads label/model from the opencode descriptor', () => {
    expect(
      localAgentMeta([
        opencode({ default_agent_id: 'glimmer', default_agent_label: 'Glimmer', default_model: 'Muse-Glimmer-1.5-30B-Uncensored' }),
      ]),
    ).toEqual({ id: 'glimmer', label: 'Glimmer', model: 'Muse-Glimmer-1.5-30B-Uncensored' });
  });

  it('defaults when no providers are loaded yet', () => {
    expect(localAgentMeta(undefined)).toEqual({ id: 'local', label: 'Local', model: '' });
  });

  it('prefers dsh when dsh advertises the active local default_agent_id', () => {
    const providers = [
      dsh({ default_agent_id: 'deepseek', default_agent_label: 'DeepSeek', default_model: 'DeepSeek-V4.1-Flash-1214' }),
      opencode(),
    ];
    expect(localAgentMeta(providers)).toEqual({
      id: 'deepseek',
      label: 'DeepSeek',
      model: 'DeepSeek-V4.1-Flash-1214',
    });
    expect(localProviderLabel(providers)).toBe('DeepSeek Harness');
    expect(defaultAgentOption(providers[0])).toMatchObject({
      provider: 'dsh',
      baseId: 'deepseek',
      label: '+ deepseek',
      role: 'local_worker',
    });
    expect(defaultAgentOption(providers[1])).toMatchObject({
      provider: 'opencode',
      baseId: 'opencode',
      label: '+ opencode',
      role: 'local_worker',
    });
  });
});
