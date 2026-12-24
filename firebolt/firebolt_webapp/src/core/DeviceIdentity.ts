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
 * @file Device identity: discovers the device MAC through Thunder DeviceInfo.1.addresses and derives the
 * device-specific Broker topic id from it.
 */

import { runtimeConfig } from '../config/runtime';
import { logger } from '../utils/Logger';

const DISCOVERY_TIMEOUT_MS = 8000;
const MAC_PATTERN = /^[0-9a-f]{2}([:-][0-9a-f]{2}){5}$/i;

function normalizeMac(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const mac = value.trim();
  if (!MAC_PATTERN.test(mac)) return null;
  const hex = mac.replace(/[:-]/g, '').toLowerCase();
  if (/^0+$/.test(hex) || /^f+$/.test(hex)) return null;
  return hex.match(/../g)!.join(':').toUpperCase();
}

/** Picks the MAC of the configured interface; throws when it is missing, unusable or ambiguous. */
export function selectMacAddress(result: unknown, deviceInterface: string): string {
  if (!Array.isArray(result)) throw new Error('DeviceInfo.1.addresses returned an unexpected response');
  const wanted = deviceInterface.trim().toLowerCase();
  const candidates = result.filter(
    (entry: any) => entry && typeof entry.name === 'string' && entry.name.trim().toLowerCase() === wanted
  );
  if (!candidates.length) throw new Error(`Interface "${deviceInterface}" not found in DeviceInfo.1.addresses`);
  const macs = new Set<string>();
  for (const entry of candidates) {
    const mac = normalizeMac((entry as any).mac);
    if (mac) macs.add(mac);
  }
  if (!macs.size) throw new Error(`Interface "${deviceInterface}" has no usable MAC address`);
  if (macs.size > 1) throw new Error(`Interface "${deviceInterface}" has ambiguous MAC addresses`);
  return [...macs][0];
}

export async function fetchDeviceMac(url: string, deviceInterface: string): Promise<string> {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), DISCOVERY_TIMEOUT_MS);
  try {
    // text/plain keeps this a CORS "simple" request (no preflight) where supported.
    const response = await fetch(url, {
      method: 'POST',
      headers: { 'Content-Type': 'text/plain' },
      body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'DeviceInfo.1.addresses', params: {} }),
      signal: controller.signal
    });
    if (!response.ok) throw new Error(`Thunder DeviceInfo request failed with HTTP ${response.status}`);
    const body = await response.json();
    if (body?.error) throw new Error(`DeviceInfo.1.addresses error: ${body.error.message ?? JSON.stringify(body.error)}`);
    return selectMacAddress(body?.result, deviceInterface);
  } catch (error) {
    if (controller.signal.aborted) throw new Error(`Device identity discovery timed out after ${DISCOVERY_TIMEOUT_MS / 1000}s`);
    throw error;
  } finally {
    clearTimeout(timer);
  }
}

/** Ensures runtimeConfig has a Broker identity; skips discovery when one is already configured. */
export async function resolveDeviceIdentity(): Promise<void> {
  if (runtimeConfig.brokerUuid) return;
  const mac = await fetchDeviceMac(runtimeConfig.deviceInfoUrl, runtimeConfig.deviceInterface);
  runtimeConfig.macAddress = mac;
  runtimeConfig.brokerUuid = mac.replace(/:/g, '');
  logger.info(`Discovered device identity from ${runtimeConfig.deviceInterface}: ${mac}`);
}
