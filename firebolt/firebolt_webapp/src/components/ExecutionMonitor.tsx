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
 * @file Screen shown when the certification framework drives the app (not standalone): tells the viewer that
 * test execution is in progress and lists the commands the framework is running.
 */

import { useEffect, useState } from 'preact/hooks';
import { eventBus } from '../core/EventBus';
import { runtimeConfig } from '../config/runtime';
import type { CommandActivity, ConnectionState, TestCaseProgress } from '../types';

export type ExecutionPhase = 'connecting' | 'unreachable' | 'waiting' | 'running' | 'idle' | 'reconnecting' | 'completed';

const RECENT_LIMIT = 8;
// With no command for this long the framework is between steps (event waits, lifecycle transitions).
export const IDLE_AFTER_MS = 15000;

export function executionPhase(state: {
  broker: ConnectionState;
  started: boolean;
  inFlight: number;
  idleMs: number;
  progress?: TestCaseProgress | null;
}): ExecutionPhase {
  const progress = state.progress;
  if (progress && progress.current === progress.total && progress.status !== 'RUNNING') return 'completed';
  if (state.broker !== 'connected') {
    if (state.started) return 'reconnecting';
    return state.broker === 'error' ? 'unreachable' : 'connecting';
  }
  if (!state.started) return 'waiting';
  return state.inFlight > 0 || state.idleMs < IDLE_AFTER_MS ? 'running' : 'idle';
}

const PHASE_TEXT: Record<ExecutionPhase, { title: string; detail: string }> = {
  completed: {
    title: 'Certification Suite Execution Complete',
    detail: 'All selected test cases have finished.'
  },
  connecting: {
    title: 'Connecting to the Certification Framework',
    detail: 'Connecting to the Firebolt certification framework…'
  },
  unreachable: {
    title: 'Certification Framework Unreachable',
    detail: 'The framework is not reachable yet. Retrying the connection automatically…'
  },
  waiting: {
    title: 'Ready for the Certification Suite Execution',
    detail: 'Connected to the framework. Waiting for the test execution to start…'
  },
  running: {
    title: 'Certification Suite Execution in Progress',
    detail: 'The framework is running Firebolt API tests on this device.'
  },
  idle: {
    title: 'Waiting for the Next Certification Test Step',
    detail: 'Waiting for the next test step from the framework…'
  },
  reconnecting: {
    title: 'Certification Connection Interrupted',
    detail: 'Connection to the framework was interrupted. Reconnecting…'
  }
};

const TASK_LABELS: Record<string, string> = {
  callMethod: 'API call',
  'firebolt.invoke': 'API call',
  registerEvent: 'Event listener',
  getEventResponse: 'Event check',
  clearEventHandler: 'Clear listener',
  clearAllListeners: 'Clear listeners',
  callLifecycle: 'Lifecycle',
  startLifecycleRecording: 'Lifecycle recording',
  stopLifecycleRecording: 'Lifecycle recording',
  healthCheck: 'Health check',
  health: 'Health check',
  getBrokerStatus: 'Connection check'
};

export function formatElapsed(ms: number): string {
  const total = Math.max(0, Math.floor(ms / 1000));
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
}

function clock(ts: number): string {
  return new Date(ts).toTimeString().slice(0, 8);
}

export function ExecutionMonitor({ broker }: { broker: ConnectionState }) {
  const [recent, setRecent] = useState<CommandActivity[]>([]);
  const [inFlight, setInFlight] = useState(0);
  const [progress, setProgress] = useState<TestCaseProgress | null>(null);
  const [errors, setErrors] = useState(0);
  const [startedAt, setStartedAt] = useState<number | null>(null);
  const [lastActivityAt, setLastActivityAt] = useState(0);
  const [now, setNow] = useState(Date.now());

  useEffect(() => {
    const timer = window.setInterval(() => setNow(Date.now()), 1000);
    const offProgress = eventBus.on<TestCaseProgress>('test-case-progress', (value) => {
      setProgress(value);
      setStartedAt((s) => s ?? Date.now());
      setLastActivityAt(Date.now());
    });
    const offStart = eventBus.on<CommandActivity>('command-start', (a) => {
      setLastActivityAt(a.startedAt);
      setInFlight((n) => n + 1);
      setRecent((list) => [a, ...list].slice(0, RECENT_LIMIT));
    });
    const offEnd = eventBus.on<CommandActivity>('command-end', (a) => {
      setLastActivityAt(Date.now());
      setInFlight((n) => Math.max(0, n - 1));
      if (!a.ok) setErrors((n) => n + 1);
      setRecent((list) => list.map((item) => (item.id === a.id ? a : item)));
    });
    return () => {
      window.clearInterval(timer);
      offStart();
      offEnd();
      offProgress();
    };
  }, []);

  const phase = executionPhase({ broker, started: startedAt !== null, inFlight, idleMs: now - lastActivityAt, progress });
  const text = PHASE_TEXT[phase];
  const casesCompleted = phase === 'completed';
  const current = recent.find((a) => a.durationMs === undefined) || (phase === 'running' ? recent[0] : undefined);

  return (
    <main class={`exec-monitor phase-${phase}`}>
      <section class="exec-hero">
        <div class={`exec-indicator${phase === 'unreachable' ? ' alert' : ''}`} aria-hidden="true">
          <span class="exec-ring" />
          <span class="exec-core" />
        </div>
        <div class="exec-headline">
          <h1>{text.title}</h1>
          <p>{text.detail}</p>
          {progress && !casesCompleted && (
            <p class="exec-current">
              <span>
                Test case {progress.current} of {progress.total}
                {progress.status === 'RUNNING' ? ' - In progress' : ` - ${progress.status}`}
              </span>
              <strong title={progress.name}>{progress.id}</strong>
            </p>
          )}
          {!progress && current && (
            <p class="exec-current">
              <span>{TASK_LABELS[current.task] || current.task || 'Command'}</span>
              <strong>{current.target || '—'}</strong>
            </p>
          )}
        </div>
      </section>

      <section class="exec-stats">
        <Stat label="Elapsed" value={startedAt === null ? '--:--' : formatElapsed(now - startedAt)} />
        <Stat label="Test cases executed" value={progress ? `${progress.completed} / ${progress.total}` : '--'} />
        <Stat label="Error responses" value={String(errors)} tone={errors ? 'warn' : undefined} />
        <Stat label="Device" value={runtimeConfig.macAddress || runtimeConfig.platform} small />
      </section>

      <section class="exec-activity">
        <h3>Recent activity</h3>
        {recent.length === 0 ? (
          <p class="exec-empty">No test steps received yet.</p>
        ) : (
          <ul>
            {recent.map((a) => (
              <li key={a.id} class={a.durationMs === undefined ? 'pending' : a.ok ? 'ok' : 'bad'}>
                <span class="exec-time">{clock(a.startedAt)}</span>
                <span class="exec-task">{TASK_LABELS[a.task] || a.task || 'Command'}</span>
                <span class="exec-target">{a.target || '—'}</span>
                <span class="exec-result">
                  {a.durationMs === undefined ? 'Running…' : `${a.ok ? 'Done' : 'Error'} · ${a.durationMs} ms`}
                </span>
              </li>
            ))}
          </ul>
        )}
      </section>

      <footer class="exec-note">
        Test execution is controlled by the TDK Firebolt certification framework. Results are validated by the
        framework and published to the TDK report. Please do not close this app or press any keys until the run
        finishes.
      </footer>
    </main>
  );
}

function Stat({ label, value, tone, small }: { label: string; value: string; tone?: 'warn'; small?: boolean }) {
  return (
    <div class={`exec-stat${tone ? ` ${tone}` : ''}`}>
      <span>{label}</span>
      <strong class={small ? 'small' : ''}>{value}</strong>
    </div>
  );
}
