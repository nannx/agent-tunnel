import { describe, expect, it } from 'vitest';
import type { EventRecord } from '../types';
import {
  applyAgentStatusFrame,
  eventToChatEntry,
  eventToVisualizationMeta,
  parseWorkerStateFrame,
  stagedFrameToChatEntry,
} from './eventParser';

describe('eventParser', () => {
  it('parses worker_state frames with legacy fallback fields', () => {
    const parsed = parseWorkerStateFrame({
      state: 'waking',
      last_seen_at: 1700000100,
      wake_elapsed_sec: 12,
      queued_commands: 2,
      wake_on_app_open: true,
    });
    expect(parsed).toMatchObject({
      enabled: true,
      worker_state: 'waking',
      worker_last_seen_at: 1700000100,
      wake_elapsed_sec: 12,
      queued_commands: 2,
      wake_on_app_open: true,
    });
  });

  it('normalizes chat_entry and suppresses duplicate goal/pivot board_events', () => {
    const agentEv: EventRecord = {
      seq_id: 42,
      session_id: 'sess_1',
      agent_id: 'deepseek',
      kind: 'chat_entry',
      raw_payload: { entry_type: 'agent_message', provider: 'dsh', text: 'Done.' },
      created_at: 1700000000,
    };
    expect(eventToChatEntry(agentEv)).toMatchObject({
      seq_id: 42,
      agent_id: 'deepseek',
      entry_type: 'agent_message',
      provider: 'dsh',
      text: 'Done.',
    });

    const dupBoard: EventRecord = {
      seq_id: 43,
      session_id: 'sess_1',
      agent_id: 'user',
      kind: 'board_event',
      raw_payload: { sender: 'user', summary: 'Session Goal: test' },
      created_at: 1700000001,
    };
    expect(eventToChatEntry(dupBoard)).toBeNull();

    const realBoard: EventRecord = {
      seq_id: 44,
      session_id: 'sess_1',
      agent_id: 'agy',
      kind: 'board_event',
      raw_payload: { sender: 'agy', summary: 'Delegated to @deepseek' },
      created_at: 1700000002,
    };
    expect(eventToChatEntry(realBoard)).toMatchObject({
      seq_id: 44,
      agent_id: 'agy',
      entry_type: 'board',
      text: 'Delegated to @deepseek',
    });
  });

  it('parses staged gateway chat frames and visualize_updated metadata', () => {
    const staged = stagedFrameToChatEntry(
      {
        session_id: 'sess_1',
        command: {
          id: 9,
          idempotency_key: 'cli_abc',
          body: { target: '@agy', text: 'hello', hard_interrupt: true },
        },
      },
      1700000000000
    );
    expect(staged).toEqual({
      sessionId: 'sess_1',
      entry: {
        seq_id: -9,
        session_id: 'sess_1',
        agent_id: 'user',
        entry_type: 'user_prompt',
        target: '@agy',
        text: 'hello',
        hard_interrupt: true,
        created_at: 1700000000,
        optimistic: true,
        delivery_state: 'queued',
        command_id: 'cli_abc',
      },
    });

    const viz = eventToVisualizationMeta({
      seq_id: 50,
      session_id: 'sess_1',
      kind: 'visualize_updated',
      raw_payload: {
        version: 4,
        title: 'Audit',
        mode: 'report',
        author: 'agy',
        summary: 'Updated',
        commit_sha: 'abcdef1',
      },
      created_at: 1700000050,
    });
    expect(viz).toMatchObject({
      session_id: 'sess_1',
      version: 4,
      mode: 'report',
      author: 'agy',
      commit_sha: 'abcdef1',
    });
  });

  it('tracks live thought text across tool calls and clears on terminal state', () => {
    const s1 = applyAgentStatusFrame(undefined, {
      state: 'RUNNING',
      activity: 'Thinking: Step 1',
      thought: 'Step 1: inspect hours\nStep 2: check parking',
    });
    expect(s1).toEqual({
      state: 'RUNNING',
      activity: 'Thinking: Step 1',
      thought: 'Step 1: inspect hours\nStep 2: check parking',
    });

    // Tool call status update without `thought` preserves the latest thought for open Thinking card
    const s2 = applyAgentStatusFrame(s1, {
      state: 'RUNNING',
      activity: 'Fetch oaklandzoo.org/visit',
    });
    expect(s2).toEqual({
      state: 'RUNNING',
      activity: 'Fetch oaklandzoo.org/visit',
      thought: 'Step 1: inspect hours\nStep 2: check parking',
    });

    // Terminal state clears ephemeral thought
    const s3 = applyAgentStatusFrame(s2, {
      state: 'IDLE',
      activity: '',
    });
    expect(s3).toEqual({
      state: 'IDLE',
      activity: '',
      thought: undefined,
    });
  });
});
