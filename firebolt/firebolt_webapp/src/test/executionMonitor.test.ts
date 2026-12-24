/*
 * If not stated otherwise in this file or this component's Licenses.txt file the
 * following copyright and licenses apply:
 *
 * Copyright 2026 RDK Management
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 * http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/**
 * @file Tests for the certification run progress screen: command activity events and the displayed phase.
 */

import { describe, expect, it, vi } from 'vitest';
import type { VNode } from 'preact';
import { useState } from 'preact/hooks';

vi.mock('preact/hooks', () => ({ useState: vi.fn(), useEffect: vi.fn() }));
vi.mock('../config/runtime', () => ({
  runtimeConfig: { logLevel: 'ERROR', appId: 'cert.app', standalone: false, macAddress: '', platform: 'test' }
}));
vi.mock('../core/CertificationEngine', () => ({ certificationEngine: {} }));
vi.mock('../firebolt/EventManager', () => ({ eventManager: {} }));
vi.mock('../providers/ProviderManager', () => ({ providerManager: {} }));
vi.mock('../lifecycle/LifecycleManager', () => ({ lifecycleManager: {} }));
vi.mock('../reports/ReportExporter', () => ({}));
import { commandRouter } from '../core/CommandRouter';
import { eventBus } from '../core/EventBus';
import { ExecutionMonitor, executionPhase, formatElapsed, IDLE_AFTER_MS } from '../components/ExecutionMonitor';
import type { CommandActivity, TestCaseProgress } from '../types';

describe('Execution monitor', () => {
  it('retains the final count tile but hides case details in the completed headline', () => {
    vi.mocked(useState)
      .mockReturnValueOnce([[], vi.fn()])
      .mockReturnValueOnce([0, vi.fn()])
      .mockReturnValueOnce([{
        current: 14, total: 14, completed: 14, id: 'last-case', name: 'Last case', status: 'SUCCESS'
      }, vi.fn()])
      .mockReturnValueOnce([0, vi.fn()])
      .mockReturnValueOnce([1000, vi.fn()])
      .mockReturnValueOnce([2000, vi.fn()])
      .mockReturnValueOnce([2000, vi.fn()]);

    const view = ExecutionMonitor({ broker: 'connected' });
    const [hero, stats] = view.props.children;
    const headline = hero.props.children[1];
    expect(headline.props.children[0].props.children).toBe('Certification Suite Execution Complete');
    expect(headline.props.children.slice(2).every((child: unknown) => !child)).toBe(true);
    const count = stats.props.children.find(
      (child: VNode<{ label: string; value: string }>) => child.props.label === 'Test cases executed'
    );
    expect(count.props.value).toBe('14 / 14');
  });

  it('forwards authoritative case progress without treating it as an API command', async () => {
    const progress: TestCaseProgress = {
      current: 3, total: 14, completed: 2, id: 'device.uid', name: 'Device UID', status: 'RUNNING'
    };
    const onProgress = vi.fn();
    const onCommand = vi.fn();
    const offProgress = eventBus.on<TestCaseProgress>('test-case-progress', onProgress);
    const offCommand = eventBus.on<CommandActivity>('command-start', onCommand);
    try {
      await expect(commandRouter.handle({ task: 'testCaseProgress', params: progress })).resolves.toEqual({
        status: 'OK'
      });
      expect(onProgress).toHaveBeenCalledWith(progress);
      expect(onCommand).not.toHaveBeenCalled();
    } finally {
      offProgress();
      offCommand();
    }
  });

  it.each([
    { current: 0 }, { current: 15 }, { total: 0 }, { completed: -1 }, { completed: 3 },
    { current: 1.5 }, { status: 'UNKNOWN' }, { id: null }
  ])('rejects invalid case progress: %j', async (invalid) => {
    const onProgress = vi.fn();
    const off = eventBus.on<TestCaseProgress>('test-case-progress', onProgress);
    try {
      const response = await commandRouter.handle({
        task: 'testCaseProgress',
        params: {
          current: 3, total: 14, completed: 2, id: 'device.uid', name: 'Device UID', status: 'RUNNING',
          ...invalid
        }
      });
      expect(response.error).toBe('Invalid test case progress');
      expect(onProgress).not.toHaveBeenCalled();
    } finally {
      off();
    }
  });

  it('responds to the broker connection check', async () => {
    await expect(commandRouter.handle({ task: 'getBrokerStatus' })).resolves.toEqual({
      brokerStatus: 'Connection successful'
    });
  });

  it('publishes start and end activity for each framework command', async () => {
    const seen: [string, CommandActivity][] = [];
    const offStart = eventBus.on<CommandActivity>('command-start', (a) => seen.push(['start', a]));
    const offEnd = eventBus.on<CommandActivity>('command-end', (a) => seen.push(['end', a]));
    await commandRouter.handle({ task: 'healthCheck' });
    await commandRouter.handle({ task: 'unknownTask', params: { method: 'device.uid' } });
    offStart();
    offEnd();
    expect(seen.map(([kind, a]) => [kind, a.task, a.target])).toEqual([
      ['start', 'healthCheck', ''],
      ['end', 'healthCheck', ''],
      ['start', 'unknownTask', 'device.uid'],
      ['end', 'unknownTask', 'device.uid']
    ]);
    expect(seen[1][1].ok).toBe(true);
    expect(seen[3][1].ok).toBe(false);
  });

  it('derives the phase from the connection and command activity', () => {
    const base = { broker: 'connected' as const, started: true, inFlight: 0, idleMs: 0 };
    expect(executionPhase({ ...base, broker: 'connecting', started: false })).toBe('connecting');
    expect(executionPhase({ ...base, broker: 'error', started: false })).toBe('unreachable');
    expect(executionPhase({ ...base, started: false })).toBe('waiting');
    expect(executionPhase(base)).toBe('running');
    expect(executionPhase({ ...base, idleMs: IDLE_AFTER_MS })).toBe('idle');
    expect(executionPhase({ ...base, idleMs: IDLE_AFTER_MS, inFlight: 1 })).toBe('running');
    expect(executionPhase({ ...base, broker: 'disconnected' })).toBe('reconnecting');
  });

  it.each(['SUCCESS', 'FAILURE', 'SKIPPED'] as const)(
    'keeps the run completed after the last case ends with %s, even if the broker disconnects',
    (status) => {
      expect(executionPhase({
        broker: 'disconnected', started: true, inFlight: 0, idleMs: IDLE_AFTER_MS,
        progress: { current: 14, total: 14, completed: status === 'SKIPPED' ? 13 : 14,
          id: 'last-case', name: 'Last case', status }
      })).toBe('completed');
    }
  );

  it('does not complete while the final case is still running or an earlier case has finished', () => {
    const base = { broker: 'connected' as const, started: true, inFlight: 0, idleMs: 0 };
    const progress: TestCaseProgress = {
      current: 14, total: 14, completed: 13, id: 'last-case', name: 'Last case', status: 'RUNNING'
    };
    expect(executionPhase({ ...base, progress })).toBe('running');
    expect(executionPhase({ ...base, progress: { ...progress, current: 13, status: 'SUCCESS' } })).toBe('running');
  });

  it('formats elapsed time', () => {
    expect(formatElapsed(65000)).toBe('01:05');
    expect(formatElapsed(3725000)).toBe('1:02:05');
  });
});
