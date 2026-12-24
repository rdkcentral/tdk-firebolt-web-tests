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
 * @file WebSocket broker client: subscribes to the app's command topic, passes commands to CommandRouter and
 * publishes the responses. Not used in standalone mode.
 */

import { runtimeConfig } from '../config/runtime';
import { commandRouter } from '../core/CommandRouter';
import { eventBus } from '../core/EventBus';
import { logger } from '../utils/Logger';
import type { ConnectionState } from '../types';

export class BrokerClient {
  private ws: WebSocket | null = null;
  private reconnectTimer: number | null = null;
  private attempts = 0;
  private manuallyClosed = false;

  get subscribeTopic(): string {
    return `${runtimeConfig.brokerUuid}_${runtimeConfig.appId}${runtimeConfig.brokerSubscribeSuffix}`;
  }
  get publishTopic(): string {
    return `${runtimeConfig.brokerUuid}_${runtimeConfig.appId}${runtimeConfig.brokerPublishSuffix}`;
  }

  connect(): void {
    if (!runtimeConfig.brokerUuid) {
      this.state('error');
      logger.error('Broker not connected: device identity (brokerUuid) is empty');
      return;
    }
    if (
      !runtimeConfig.brokerUrl ||
      this.ws?.readyState === WebSocket.OPEN ||
      this.ws?.readyState === WebSocket.CONNECTING
    )
      return;
    this.manuallyClosed = false;
    this.state('connecting');
    try {
      this.ws = new WebSocket(runtimeConfig.brokerUrl);
      this.ws.addEventListener('open', () => {
        this.attempts = 0;
        this.state('connected');
        this.send({ operation: 'sub', topic: this.subscribeTopic });
        logger.info(`Broker connected ${runtimeConfig.brokerUrl}; subscribed ${this.subscribeTopic}`);
      });
      this.ws.addEventListener('message', (event) => this.onMessage(String(event.data)));
      this.ws.addEventListener('close', () => {
        this.state('disconnected');
        if (!this.manuallyClosed) this.scheduleReconnect();
      });
      this.ws.addEventListener('error', (e) => {
        this.state('error');
        logger.warn('Broker WebSocket error', e);
      });
    } catch (error) {
      this.state('error');
      logger.error('Unable to establish broker connection', error);
      this.scheduleReconnect();
    }
  }

  close(): void {
    this.manuallyClosed = true;
    if (this.reconnectTimer) window.clearTimeout(this.reconnectTimer);
    this.reconnectTimer = null;
    this.ws?.close();
    this.ws = null;
    this.state('disconnected');
  }
  isConnected(): boolean {
    return this.ws?.readyState === WebSocket.OPEN;
  }

  publish(topic: string, message: unknown, headers?: unknown): boolean {
    if (!topic || !this.isConnected()) return false;
    const payload: any = { message: typeof message === 'string' ? message : JSON.stringify(message) };
    if (headers) payload.headers = headers;
    return this.send({ operation: 'pub', topic, payload });
  }

  private async onMessage(raw: string): Promise<void> {
    const unwrapped = this.unwrap(raw);
    if (!unwrapped) return;
    const { command, headers } = unwrapped;
    const responseTopic = command?.params?.responseTopic || command?.responseTopic || this.publishTopic;
    try {
      const response = await commandRouter.handle(command);
      if (response !== undefined) this.publish(responseTopic, response, headers);
    } catch (error) {
      this.publish(
        responseTopic,
        { code: 'FireboltCertificationError', message: error instanceof Error ? error.message : String(error) },
        headers
      );
    }
  }

  private unwrap(raw: string): { command: any; headers?: unknown } | null {
    try {
      const frame = JSON.parse(raw);
      let payload: any = frame?.payload?.message ?? frame?.payload ?? frame;
      const headers = frame?.payload?.headers || frame?.headers;
      if (typeof payload === 'string') payload = JSON.parse(payload);
      // Current broker server wrapper: { operation, topic, payload: "{\"data\":{\"query\":\"...\"}}" }
      if (payload?.data?.query !== undefined) {
        let query: any = payload.data.query;
        for (let i = 0; i < 3 && typeof query === 'string'; i++) {
          try {
            query = JSON.parse(query);
          } catch {
            break;
          }
        }
        payload = query;
      }
      return { command: payload, headers };
    } catch (error) {
      logger.warn('Broker notification parse failed', { raw, error });
      return null;
    }
  }
  private send(message: unknown): boolean {
    if (!this.isConnected()) return false;
    try {
      this.ws!.send(JSON.stringify(message));
      return true;
    } catch (error) {
      logger.error('Broker send failed', error);
      return false;
    }
  }
  private state(state: ConnectionState): void {
    eventBus.emit('broker-state', state);
  }
  private scheduleReconnect(): void {
    if (this.reconnectTimer || this.manuallyClosed) return;
    const delay = Math.min(30000, 1000 * Math.pow(2, this.attempts++));
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      this.connect();
    }, delay);
  }
}
export const brokerClient = new BrokerClient();
