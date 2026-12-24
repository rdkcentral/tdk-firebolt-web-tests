/**
 * @file Tests for DeviceIdentity: interface selection, validation and discovery failures.
 */

import { describe, expect, it } from 'vitest';
import { vi } from 'vitest';
vi.mock('../config/runtime', () => ({ runtimeConfig: { logLevel: 'ERROR' } }));
import { selectMacAddress } from '../core/DeviceIdentity';

describe('selectMacAddress', () => {
  it('selects the configured interface', () => {
    const r = [
      { name: 'wlan0', mac: '11:22:33:44:55:66' },
      { name: 'eth0', mac: 'aa:bb:cc:dd:ee:01' }
    ];
    expect(selectMacAddress(r, 'eth0')).toBe('AA:BB:CC:DD:EE:01');
  });
  it('rejects missing, unusable and ambiguous identities', () => {
    expect(() => selectMacAddress([], 'eth0')).toThrow();
    expect(() => selectMacAddress({}, 'eth0')).toThrow();
    expect(() => selectMacAddress([{ name: 'eth0', mac: '00:00:00:00:00:00' }], 'eth0')).toThrow();
    expect(() =>
      selectMacAddress(
        [
          { name: 'eth0', mac: 'aa:bb:cc:dd:ee:01' },
          { name: 'eth0', mac: 'aa:bb:cc:dd:ee:02' }
        ],
        'eth0'
      )
    ).toThrow(/ambiguous/);
  });
});
