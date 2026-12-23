/**
 * @file Tests for broker configuration supplied through URL and Firebolt initialization parameters.
 */

import { afterEach, describe, expect, it, vi } from 'vitest';

afterEach(() => {
  vi.unstubAllGlobals();
  vi.resetModules();
});

async function loadRuntime(search: string) {
  vi.stubGlobal('window', { location: { search } });
  return import('../config/runtime');
}

describe('Broker runtime configuration', () => {
  it.each(['ws://tm.example:8443/firebolt-broker', 'wss://tm.example/firebolt-broker'])(
    'reads broker_url from the app URL: %s',
    async (url) => {
      const { runtimeConfig } = await loadRuntime(
        `?broker_url=${encodeURIComponent(url)}&broker_uuid=AABBCCDDEEFF`
      );
      expect(runtimeConfig.brokerUrl).toBe(url);
      expect(runtimeConfig.brokerUuid).toBe('AABBCCDDEEFF');
    }
  );

  it('applies broker initialization settings without overriding the URL identity', async () => {
    const { applyRuntimeParams, runtimeConfig } = await loadRuntime('?broker_uuid=AABBCCDDEEFF');
    applyRuntimeParams({
      broker_url: 'ws://tm.example:8443/firebolt-broker',
      broker_uuid: '112233445566',
      brokerSubscribeSuffix: '_commands',
      brokerPublishSuffix: '_responses'
    });
    expect(runtimeConfig.brokerUrl).toBe('ws://tm.example:8443/firebolt-broker');
    expect(runtimeConfig.brokerUuid).toBe('AABBCCDDEEFF');
    expect(runtimeConfig.brokerSubscribeSuffix).toBe('_commands');
    expect(runtimeConfig.brokerPublishSuffix).toBe('_responses');
  });

  it('derives the broker identity from the MAC when no explicit identity is configured', async () => {
    const { applyRuntimeParams, runtimeConfig } = await loadRuntime('?macaddress=AA:BB:CC:DD:EE:FF');
    expect(runtimeConfig.brokerUuid).toBe('AABBCCDDEEFF');
    applyRuntimeParams({ macaddress: '11:22:33:44:55:66' });
    expect(runtimeConfig.brokerUuid).toBe('112233445566');
  });
});
